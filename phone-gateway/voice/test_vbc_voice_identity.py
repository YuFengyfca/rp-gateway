#!/usr/bin/env python3
"""Validate complete CPU-feature profiles without ELF inputs or phone access."""
from pathlib import Path
import ast
import hashlib
import itertools
import unittest


def load_digest_function():
    path = Path(__file__).with_name("generate_vbc_voice_identity.py")
    node = next(n for n in ast.parse(path.read_text()).body
                if isinstance(n, ast.FunctionDef) and n.name == "function_digests")
    scope = {"hashlib": hashlib, "itertools": itertools}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), scope)
    return scope["function_digests"]


class IdentityProfileTests(unittest.TestCase):
    def setUp(self):
        self.digest = load_digest_function()
        # Original LDRs and replacement LDARs; no executable code is run.
        self.original = bytes.fromhex("080140b9" * 4)
        self.replacement = bytes.fromhex("08fddf88" * 4)
        self.image = self.original + bytes(16) + self.replacement

    def test_unmodified_function_sha256(self):
        self.assertEqual(self.digest(self.image, 0x1000, 0x1000, 16, []),
                         [hashlib.sha256(self.original).digest()])

    def test_same_feature_switches_every_site(self):
        rows = [(0x1000, 0x1020, 1, 4, 4), (0x1008, 0x1028, 1, 4, 4)]
        digests = self.digest(self.image, 0x1000, 0x1000, 16, rows)
        full = bytearray(self.original)
        full[0:4] = full[8:12] = self.replacement[:4]
        partial = bytearray(self.original)
        partial[0:4] = self.replacement[:4]
        self.assertEqual(digests, [hashlib.sha256(self.original).digest(), hashlib.sha256(full).digest()])
        self.assertNotIn(hashlib.sha256(partial).digest(), digests)

    def test_independent_features_have_four_complete_profiles(self):
        rows = [(0x1000, 0x1020, 1, 4, 4), (0x1008, 0x1028, 5, 4, 4)]
        self.assertEqual(len(self.digest(self.image, 0x1000, 0x1000, 16, rows)), 4)

    def test_other_byte_changes_are_not_accepted(self):
        allowed = self.digest(self.image, 0x1000, 0x1000, 16, [(0x1000, 0x1020, 1, 4, 4)])
        altered = bytearray(self.original)
        altered[-1] ^= 1
        self.assertNotIn(hashlib.sha256(altered).digest(), allowed)

    def test_pc_relative_replacements_require_new_review(self):
        for word in (0x14000001, 0x54000020, 0x34000020, 0x36000020, 0x10000000, 0x90000000, 0x18000000):
            with self.subTest(word=hex(word)):
                image = self.image[:32] + word.to_bytes(4, "little") + self.image[36:]
                with self.assertRaisesRegex(ValueError, "PC-relative"):
                    self.digest(image, 0x1000, 0x1000, 16, [(0x1000, 0x1020, 1, 4, 4)])

    def test_unknown_feature_lengths_and_overlaps_are_rejected(self):
        for rows in ([(0x1000, 0x1020, 63, 4, 0)], [(0x1000, 0x1020, 2, 4, 4)],
                     [(0x1000, 0x1020, 1, 4, 8)], [(0x1000, 0x1020, 1, 3, 3)],
                     [(0x1000, 0x1020, 1, 4, 4), (0x1000, 0x1024, 5, 4, 4)]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.digest(self.image, 0x1000, 0x1000, 16, rows)

    def test_outside_image_and_partial_function_sites_are_rejected(self):
        for start, size, rows in ((0x0FFC, 16, []), (0x1000, 100, []),
                                  (0x1004, 8, [(0x1000, 0x1020, 1, 8, 8)]),
                                  (0x1000, 16, [(0x1000, 0x1030, 1, 4, 4)])):
            with self.subTest(start=start, size=size), self.assertRaises(ValueError):
                self.digest(self.image, 0x1000, start, size, rows)


if __name__ == "__main__":
    unittest.main()
