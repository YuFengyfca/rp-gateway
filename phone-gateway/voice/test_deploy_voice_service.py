"""Deployment commit/rollback boundaries without a server or device."""
import types
import unittest
from unittest.mock import patch
import uuid
import json
import deploy_voice_service as deploy


class DeploymentChecks(unittest.TestCase):
    def test_progress_lines_do_not_replace_owned_terminal_call_result(self):
        final={'publicUrl':'https://works.caufo.me/call/','owner':'owner','attempt':'attempt','disconnected':True}
        progress={'phase':'public-call-media-observed','attempt':'attempt','media':{'samples':3}}
        output='\n'.join(json.dumps(row) for row in [progress,final])
        self.assertEqual(deploy.parse_public_ui_result(output,'owner','attempt'),final)
        for invalid in [json.dumps(progress),output+'\n'+json.dumps(final)]:
            with self.assertRaises(RuntimeError):deploy.parse_public_ui_result(invalid,'owner','attempt')
        with self.assertRaises(RuntimeError):deploy.parse_public_ui_result(output,'foreign','attempt')
        with self.assertRaises(RuntimeError):deploy.parse_public_ui_result(output,'owner','other')

    def run_case(self,failure=None):
        calls=[];owner=str(uuid.uuid4())
        def step(name):
            calls.append(name)
            if failure==name:raise RuntimeError(name)
        phone=types.SimpleNamespace(root=lambda command:step('phone-commit'))
        native=types.SimpleNamespace(directory='/owned/stage',owner_token='a'*32,phone=phone,
            installed_sha=lambda:deploy.REVIEWED_BACKEND)
        device=types.SimpleNamespace(candidate_sha=deploy.REVIEWED_BACKEND,device=native,
            preflight=lambda:step('preflight'),stage=lambda attempt:step('stage'),install=lambda:step('install'),
            ready=lambda:step('ready'),restore=lambda:step('restore'))
        def root(command):
            step('enable');return json.dumps({'enabled':True,'owner':owner})
        server=types.SimpleNamespace(inspect=lambda:step('server-inspect'),wait_gateway=lambda:step('gateway-ready'),root=root)
        record=lambda phase,**fields:step('record:'+phase)
        with patch.object(deploy,'server_python',lambda server,source:step('server-file')), \
             patch.object(deploy,'bootstrap_check',lambda:{'httpsOwnerBootstrap':True}), \
             patch.object(deploy,'save',lambda path,state:step('state-saved')):
            try:deploy.deploy(server,device,owner,record)
            except RuntimeError:
                if failure is None:raise
        return calls

    def test_install_failure_restores_uncommitted_candidate(self):
        calls=self.run_case('install');self.assertIn('restore',calls);self.assertNotIn('enable',calls)

    def test_activation_follows_phone_commit_and_retains_reviewed_backend(self):
        calls=self.run_case();self.assertLess(calls.index('phone-commit'),calls.index('enable'))
        self.assertNotIn('restore',calls);self.assertIn('state-saved',calls)

    def test_unknown_server_result_preserves_committed_recovery_material(self):
        calls=self.run_case('enable');self.assertNotIn('restore',calls)
        self.assertIn('record:phone-committed-server-result-unconfirmed',calls)


if __name__=='__main__':unittest.main()
