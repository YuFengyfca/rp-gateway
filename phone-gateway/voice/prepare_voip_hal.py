#!/usr/bin/env python3
"""Prepare one fixed, offline UD710 experiment; never installs or loads it."""
import hashlib
from pathlib import Path

ORIGINAL_SHA = 'e84f278411815bb9b7e7546a668cfe2ffb7a633a29768a897192c0d6ffaf4d41'
OFFSET = 0x3F168
BEFORE = bytes.fromhex('40f21122')  # Thumb MOVW r2, #0x211: types 0, 4, 9
AFTER = bytes.fromhex('40f20122')   # Thumb MOVW r2, #0x201: types 0, 9
STANDBY_OFFSET = 0x37568
STANDBY_BEFORE = bytes.fromhex('01d1')  # BNE 0x3756e, otherwise reset type 4
STANDBY_AFTER = bytes.fromhex('01e0')   # B 0x3756e, retain type after cleanup
# Type 4 must retain the VOIP_RX usecase even before vendor call_status becomes
# 1/2. Removing only bit 4 skips both reclassification branches for type 4.
# Types 0 and 9 retain every original branch, including the global VoIP switch.
# do_normal_output_standby also resets type 4 after closing PCM, releasing its
# resampler and clearing its usecase. Skip only that final assignment; every
# cleanup operation and the return value remain intact. This is an offline
# experiment, not evidence of working modem audio.
PATCHES = ((OFFSET, BEFORE, AFTER),
           (STANDBY_OFFSET, STANDBY_BEFORE, STANDBY_AFTER))


def prepare(original):
    if hashlib.sha256(original).hexdigest() != ORIGINAL_SHA:
        raise ValueError('Unknown original HAL; refusing to patch')
    candidate = bytearray(original)
    permitted = set()
    for offset, before, after in PATCHES:
        if len(before) != len(after) or original[offset:offset + len(before)] != before:
            raise ValueError('Unexpected instruction')
        candidate[offset:offset + len(before)] = after
        permitted.update(range(offset, offset + len(before)))
    if len(candidate) != len(original) or any(a != b and i not in permitted
                                             for i, (a, b) in enumerate(zip(original, candidate))):
        raise ValueError('Unexpected modification outside the fixed instruction')
    return bytes(candidate)


if __name__ == '__main__':
    base = Path(__file__).resolve().parents[3]
    original = (base / 'work/phone-gateway/audio.primary.ud710.so').read_bytes()
    candidate = prepare(original)
    destination = Path(__file__).with_name('voip_audio_hal.so')
    destination.write_bytes(candidate)
    print('Prepared offline candidate: ' + hashlib.sha256(candidate).hexdigest())
    print('No phone files written, services restarted, calls made or audio played.')
