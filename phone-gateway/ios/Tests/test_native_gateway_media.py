"""Regression for result attribution and durable failure evidence, no network."""
import json
import os
import fcntl
from pathlib import Path
import tempfile
import unittest
from check_native_gateway_media import result_status,save_evidence
from check_native_runtime import runtime_locks


class ResultChecks(unittest.TestCase):
    before={'browserContacts':['old'],'nativeContacts':[],'nativeEchoChannels':0,'gsmAvailable':True}
    finished=[{'phase':'finished','passed':True}]

    def test_normal_browser_refresh_does_not_invalidate_owned_cleanup(self):
        result=result_status(self.before,{**self.before,'browserContacts':['new']},self.finished,0)
        self.assertTrue(result['passed']);self.assertTrue(result['cleanupVerified'])
        self.assertTrue(result['browserContactChanged']);self.assertTrue(result['browserRegisteredAfter'])

    def test_browser_disconnection_is_observed_not_called_preserved(self):
        result=result_status(self.before,{**self.before,'browserContacts':[]},self.finished,0)
        self.assertTrue(result['passed']);self.assertFalse(result['browserRegisteredAfter'])
        self.assertTrue(result['browserContactChanged'])

    def test_owned_contact_channel_or_phone_failure_remains_a_failure(self):
        for changes in [{'nativeContacts':['owned']},{'nativeEchoChannels':1},{'gsmAvailable':False}]:
            with self.subTest(changes=changes):
                result=result_status(self.before,{**self.before,**changes},self.finished,0)
                self.assertFalse(result['passed']);self.assertTrue(result['mediaPassed'])
                self.assertFalse(result['cleanupVerified'])

    def test_missing_postflight_preserves_media_but_never_proves_cleanup(self):
        result=result_status(self.before,None,self.finished,0,'TimeoutExpired')
        self.assertFalse(result['passed']);self.assertTrue(result['mediaPassed'])
        self.assertFalse(result['cleanupVerified']);self.assertIsNone(result['browserContactChanged'])

    def test_finished_message_without_clean_exit_is_not_media_pass(self):
        for finished,code in [(self.finished,1),([],0),(self.finished*2,0),([{'passed':False}],0)]:
            with self.subTest(finished=finished,code=code):
                self.assertFalse(result_status(self.before,self.before,finished,code)['mediaPassed'])

    def test_new_failure_atomically_replaces_old_success_and_retains_history(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'evidence.json'
            save_evidence(path,{'passed':True,'attempt':'first'})
            failure={'passed':False,'mediaPassed':True,'cleanupVerified':False,'attempt':'second'}
            save_evidence(path,failure)
            current=json.loads(path.read_text())
            self.assertFalse(current['passed']);self.assertEqual(current['previousAttempts'],[{'passed':True,'attempt':'first'}])
            self.assertEqual(path.stat().st_mode&0o777,0o600)
            self.assertEqual(list(Path(folder).glob('*.tmp')),[])


class RuntimeLockChecks(unittest.TestCase):
    def test_existing_legacy_owner_is_preserved(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);path=root/'voice-call.lock';path.write_text('web-owner')
            with self.assertRaises(FileExistsError),runtime_locks(root):pass
            self.assertEqual(path.read_text(),'web-owner')

    def test_normal_and_exceptional_exit_release_for_next_web_probe(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);path=root/'voice-call.lock'
            for failure in (False,True):
                try:
                    with runtime_locks(root):
                        with self.assertRaises(FileExistsError),runtime_locks(root):pass
                        if failure:raise ValueError('probe failed')
                except ValueError:pass
                fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
                os.close(fd);path.unlink()

    def test_busy_native_account_releases_only_the_new_voice_guard(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            with (root/'native-gateway-media.lock').open('w') as existing:
                fcntl.flock(existing,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError),runtime_locks(root):pass
                self.assertFalse((root/'voice-call.lock').exists())

    def test_replaced_guard_is_never_removed(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);path=root/'voice-call.lock'
            with runtime_locks(root):
                path.unlink();path.write_text('new-owner')
            self.assertEqual(path.read_text(),'new-owner')


if __name__=='__main__':unittest.main()
