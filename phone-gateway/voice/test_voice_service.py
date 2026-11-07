"""Normal/diagnostic gate ownership, idle activation and non-disruptive closure."""
import concurrent.futures
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
import uuid
import voice_service as service


class PBX:
    def __init__(self):self.db={'live':'0'};self.calls=0;self.commands=[]
    def cli(self,command):
        self.commands.append(command)
        if command=='core show channels count':return f'{self.calls} active channels\n{self.calls} active calls\n'
        if command=='pjsip show contacts':return 'Contact: gsmgateway/sip:gsmgateway@example hash Avail 1.0\n'
        words=command.split()
        if words[:3]==['database','put','original-sim']:
            self.db[words[3]]=words[4];return 'Updated database successfully'
        if words[:3]==['database','del','original-sim']:
            self.db.pop(words[3],None);return 'Database entry removed'
        raise AssertionError('Unexpected PBX operation: '+command)


class VoiceServiceChecks(unittest.TestCase):
    def test_outgoing_progress_follows_admission_without_answering(self):
        incoming='[gsm-in]\nexten => _!,1,Dial(PJSIP/remote,45)\n'
        echo='\n[remote-in]\nexten => media-check,1,Answer()\n same => n,Echo()\n'
        route='exten => _!,1,GotoIf($["${DB(original-sim/live)}" != "1"]?closed)\n same => n,Gosub(single-sim,s,1)\n same => n,Dial(PJSIP/gsmgateway,60,b(gsm-header^s^1(${EXTEN})))\n same => n,Hangup()\n'
        tail='\n[other]\nexten => s,1,Hangup()\n'
        original=incoming+echo+route+tail
        changed=service.outgoing_early_media_dialplan(original)
        self.assertEqual(changed.replace(' same => n,Progress()\n',''),original)
        self.assertLess(changed.index('Gosub(single-sim'),changed.index('Progress()'))
        self.assertLess(changed.index('Progress()'),changed.index('Dial(PJSIP/gsmgateway'))
        self.assertTrue(changed.startswith(incoming+echo));self.assertTrue(changed.endswith(tail))
        self.assertEqual(changed.count('Answer()'),1)
        self.assertTrue(service.outgoing_early_media_dialplan(original[:-len(tail)]).endswith('Hangup()\n'))
        for invalid in (changed,original+echo,original.replace('[remote-in]','[foreign]'),
                        original.replace('gsmgateway,60,','gsmgateway,30,')):
            with self.assertRaises(RuntimeError):service.outgoing_early_media_dialplan(invalid)

    def test_incoming_wait_preserves_outgoing_and_never_answers_the_cellular_call(self):
        incoming='[gsm-in]\nexten => _!,1,Gosub(single-sim,s,1)\n same => n,Dial(PJSIP/remote,45)\n same => n,Hangup()\n'
        outgoing='\n[remote-in]\nexten => _!,1,Dial(PJSIP/gsmgateway,60)\n'
        changed=service.incoming_wait_dialplan(incoming+outgoing)
        self.assertTrue(changed.endswith(outgoing));self.assertNotIn('Answer(',changed)
        self.assertIn('Ringing()',changed);self.assertIn('PJSIP_DIAL_CONTACTS(remote)',changed)
        self.assertIn('REMOTE_RING_LEFT} - 1',changed);self.assertIn('no-client),Hangup(18)',changed)
        self.assertEqual(changed.count('Dial('),2)
        with self.assertRaises(RuntimeError):service.incoming_wait_dialplan(changed)
        with self.assertRaises(RuntimeError):service.incoming_wait_dialplan(incoming.replace('remote,45','remote,20')+outgoing)

    def test_push_hook_is_incoming_only_and_expires_original_channel(self):
        outgoing='\n[remote-in]\nexten => _!,1,Dial(PJSIP/gsmgateway,60)\n'
        original='[gsm-in]\nexten => _!,1,Gosub(single-sim,s,1)\n same => n,Ringing()\n same => n,Dial(PJSIP/remote,45)\n'+outgoing
        changed=service.incoming_push_dialplan(original)
        self.assertIn(outgoing,changed);self.assertNotIn('Answer(',changed)
        self.assertIn('hangup_handler_push',changed);self.assertIn('agi-end,${ARG1}',changed)
        self.assertLess(changed.index('Ringing()'),changed.index('agi-start'))
        with self.assertRaises(RuntimeError):service.incoming_push_dialplan(changed)

    def test_incoming_reconnect_retries_only_changed_transport_failure(self):
        original='[gsm-in]\nexten => _!,1,Gosub(single-sim,s,1)\n same => n,Dial(PJSIP/remote,45)\n same => n,Hangup()\n\n[remote-in]\nexten => _!,1,Dial(PJSIP/gsmgateway,60)\n'
        original=service.incoming_push_dialplan(service.incoming_wait_dialplan(original))
        changed=service.incoming_reconnect_dialplan(original)
        self.assertIn('REMOTE_CONTACTS}\" = \"${REMOTE_RING_LAST}',changed)
        self.assertIn('DIALSTATUS}\" != \"CHANUNAVAIL',changed)
        self.assertIn('DIALSTATUS}\" != \"CONGESTION',changed)
        self.assertIn('/proc/uptime',changed);self.assertNotIn('${EPOCH}',changed)
        self.assertNotIn('REMOTE_RING_LEFT} - 1',changed)
        self.assertIn(original[original.index('[remote-in]'):],changed)

    def test_readiness_binds_invite_to_current_client_without_auto_answer(self):
        original='[gsm-in]\nexten => _!,1,Gosub(single-sim,s,1)\n same => n,Dial(PJSIP/remote,45)\n same => n,Hangup()\n\n[remote-in]\nexten => _!,1,Dial(PJSIP/gsmgateway,60)\n'
        current=service.incoming_reconnect_dialplan(service.incoming_push_dialplan(service.incoming_wait_dialplan(original)))
        changed=service.incoming_ready_dialplan(current)
        self.assertIn(current[current.index('[remote-in]'):],changed)
        self.assertNotIn('Answer(',changed)
        self.assertLess(changed.index('agi-await'),changed.index('Dial('))
        self.assertIn('sip:${REMOTE_READY_CONTACT}@',changed)
        self.assertIn('REMOTE_READY_LEFT',changed)
        self.assertIn('legacy-ring',changed)
        with self.assertRaises(RuntimeError):service.incoming_ready_dialplan(changed)

    def test_lost_browser_leg_retries_only_transport_failures(self):
        original='[gsm-in]\nexten => _!,1,Gosub(single-sim,s,1)\n same => n,Dial(PJSIP/remote,45)\n same => n,Hangup()\n\n[remote-in]\nexten => _!,1,Dial(PJSIP/gsmgateway,60)\n'
        ready=service.incoming_ready_dialplan(service.incoming_reconnect_dialplan(service.incoming_push_dialplan(service.incoming_wait_dialplan(original))))
        output=service.incoming_recovery_dialplan(ready)
        self.assertTrue(output.endswith(ready[ready.index('[remote-in]'):]))
        self.assertNotIn('Answer(',output)
        branch=' same => n,GotoIf($["${DIALSTATUS}" = "CHANUNAVAIL" | "${DIALSTATUS}" = "CONGESTION"]?incoming-ready-retry)\n'
        self.assertIn(branch,output)
        self.assertNotIn('BUSY',branch);self.assertNotIn('ANSWER',branch)
        self.assertIn('"${REMOTE_READY_CONTACT}" = "${REMOTE_TRIED_CONTACT}"',output)
        self.assertIn('incoming-retry-pause),Wait(1)',output)
        self.assertEqual(output.count('Dial('),ready.count('Dial('))
        with self.assertRaises(RuntimeError):service.incoming_recovery_dialplan(output)

    def setUp(self):
        self.pbx=PBX();self.folder=tempfile.TemporaryDirectory();self.owner=str(uuid.uuid4())
        self.addCleanup(self.folder.cleanup)
        self.a=patch.object(service,'cli',self.pbx.cli);self.a.start();self.addCleanup(self.a.stop)
        self.b=patch.object(service,'value',lambda key:self.pbx.db.get(key,''));self.b.start();self.addCleanup(self.b.stop)

    def change(self,action,owner=None,backend=service.REVIEWED_BACKEND):
        return service.change(action,owner or self.owner,backend,Path(self.folder.name))

    def test_activation_is_persistent_and_owned_but_places_no_call(self):
        state=self.change('enable');self.assertTrue(state['enabled']);self.assertEqual(state['owner'],self.owner)
        self.assertEqual(state['backendAttestedSha256'],service.REVIEWED_BACKEND)
        self.assertEqual(self.change('enable'),state)
        self.assertFalse(any('originate' in command or 'hangup' in command for command in self.pbx.commands))

    def test_live_diagnostic_or_foreign_owner_never_gets_overridden(self):
        for key,value in (('test-attempt',str(uuid.uuid4())),('service-owner',str(uuid.uuid4()))):
            with self.subTest(key=key):
                self.pbx.db={'live':'0',key:value}
                with self.assertRaises(RuntimeError):self.change('enable')
                self.assertEqual(self.pbx.db,{'live':'0',key:value})

    def test_busy_or_unreviewed_backend_never_opens_gate(self):
        self.pbx.calls=1
        with self.assertRaises(RuntimeError):self.change('enable')
        self.pbx.calls=0
        with self.assertRaises(RuntimeError):self.change('enable',backend='0'*64)
        self.assertEqual(self.pbx.db,{'live':'0'})

    def test_closure_stops_new_admission_without_hanging_up_existing_call(self):
        self.change('enable');self.pbx.calls=1;state=self.change('disable')
        self.assertFalse(state['enabled']);self.assertEqual(self.pbx.calls,1)
        self.assertFalse(any('hangup' in command for command in self.pbx.commands))

    def test_two_simultaneous_owners_cannot_both_commit(self):
        def attempt(owner):
            try:return self.change('enable',owner=owner)['owner']
            except RuntimeError:return None
        owners=[str(uuid.uuid4()),str(uuid.uuid4())]
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:results=list(executor.map(attempt,owners))
        self.assertEqual(len([value for value in results if value]),1)
        self.assertIn(self.pbx.db['service-owner'],owners)

    def test_message_routing_moves_only_known_endpoints_and_voice_group(self):
        ext='[single-sim]\nexten => s,1,Set(HELD=${LOCK(original-sim)})\n same => n,GotoIf($[${GROUP_COUNT(original-sim@sim)} > 0]?busy)\n same => n,Set(GROUP(sim)=original-sim)\n same => n,Hangup(17)\n'
        endpoints='[gsmgateway]\ntype=auth\npassword=keep-this\n[gsmgateway]\ntype=endpoint\ncontext=gsm-in\n[remote]\ntype=endpoint\ncontext=remote-in\n'
        patched,configuration=service.separate_message_routing(ext,endpoints)
        self.assertIn('CHANNEL(channeltype)',patched)
        self.assertIn('GROUP_COUNT(original-sim@voice)',patched)
        message=patched.split('[message-in]',1)[1]
        self.assertNotIn('Dial(',message);self.assertNotIn('Gosub(',message)
        self.assertEqual(configuration.count('message_context=message-in'),2)
        self.assertIn('password=keep-this',configuration)
        with self.assertRaises(RuntimeError):service.separate_message_routing(patched,configuration)

    def test_unknown_routing_is_never_silently_rewritten(self):
        with self.assertRaises(RuntimeError):service.separate_message_routing('[default]\n','')


if __name__=='__main__':unittest.main()
