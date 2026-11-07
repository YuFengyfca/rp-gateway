from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import configure_media_timeout as module
from configure_media_timeout import patch_config,apply_config,sha

CONFIG=b'''[remote]\ntype=auth\npassword=untouched-test-value\n[remote]\ntype=endpoint\nrtp_timeout=30\nrtp_timeout_hold=0\n[gsmgateway]\ntype=endpoint\nrtp_timeout=30\n[other]\ntype=endpoint\nrtp_timeout=30\n'''


class MediaTimeoutChecks(unittest.TestCase):
    def setUp(self):
        if not hasattr(module.os,'listxattr'):
            mock=patch.object(module.os,'listxattr',return_value=[],create=True);mock.start();self.addCleanup(mock.stop)

    def test_changes_only_two_owned_endpoint_values(self):
        changed=patch_config(CONFIG)
        self.assertEqual(changed.count(b'rtp_timeout=60'),2)
        self.assertIn(b'password=untouched-test-value',changed)
        self.assertIn(b'[other]\ntype=endpoint\nrtp_timeout=30',changed)
        self.assertEqual(patch_config(changed),changed)

    def test_unknown_missing_and_duplicate_values_are_rejected(self):
        for bad in [CONFIG.replace(b'rtp_timeout=30',b'rtp_timeout=90',1),CONFIG.replace(b'rtp_timeout=30\n',b'',1),CONFIG+b'[remote]\ntype=endpoint\nrtp_timeout=30\n']:
            with self.subTest(data=bad),self.assertRaises(ValueError):patch_config(bad)

    def test_reviewed_atomic_change_preserves_permissions_and_private_recovery(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'pjsip.conf';backup=Path(d)/'recovery'
            path.write_bytes(CONFIG);path.chmod(0o640)
            result=apply_config(path,backup,sha(CONFIG))
            self.assertTrue(result['changed']);self.assertEqual(path.read_bytes(),patch_config(CONFIG))
            self.assertEqual(path.stat().st_mode&0o777,0o640)
            self.assertEqual((backup/'pjsip.conf').read_bytes(),CONFIG)
            self.assertEqual((backup/'pjsip.conf').stat().st_mode&0o777,0o600)
            self.assertEqual(backup.stat().st_mode&0o777,0o700)
            self.assertFalse(apply_config(path,backup,sha(path.read_bytes()))['changed'])

    def test_foreign_hash_and_symlink_never_change_source(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'pjsip.conf';path.write_bytes(CONFIG)
            with self.assertRaises(ValueError):apply_config(path,Path(d)/'backup','0'*64)
            link=Path(d)/'link';link.symlink_to(path)
            with self.assertRaises(ValueError):apply_config(link,Path(d)/'backup',sha(CONFIG))
            self.assertEqual(path.read_bytes(),CONFIG)


if __name__=='__main__':unittest.main()
