import unittest
from sim_slot_routing import configure, incoming_notifications

CONFIG='''[gsm-in]
exten => _!,1,Hangup()

[remote-in]
exten => _!,1,NoOp(owned)
 same => n,Gosub(single-sim,s,1)
 same => n,Dial(PJSIP/gsmgateway,60,b(gsm-header^s^1(${EXTEN})))
 same => n,Hangup()

[gsm-header]
exten => s,1,Set(PJSIP_HEADER(add,X-GSM-Forward)=${ARG1})
 same => n,Return()
'''

class SlotRoutingTest(unittest.TestCase):
    def test_device_route_keeps_decoded_number_when_adding_slot(self):
        source=CONFIG.replace('${EXTEN}', '${OUTBOUND_NUMBER}').replace('PJSIP/gsmgateway', 'PJSIP/${VOICE_GATEWAY}')
        result=configure(source)
        self.assertIn('b(gsm-header^s^1(${OUTBOUND_NUMBER}^${GSM_SIM}))',result)
        self.assertNotIn('${EXTEN}',result)
    def test_validation_precedes_call_reservation(self):
        result=configure(CONFIG)
        self.assertLess(result.index('PJSIP_HEADER(read,X-GSM-SIM)'),result.index('Gosub(single-sim'))
        self.assertIn('^[12]?$',result)
        self.assertIn('X-GSM-SIM,2',result)
        self.assertIn('${EXTEN}^${GSM_SIM}',result)
        self.assertIn('PJSIP_HEADER(add,X-GSM-SIM)=${ARG2}',result)
        self.assertEqual(result.split('[remote-in]')[0],CONFIG.split('[remote-in]')[0])
    def test_incoming_slot_metadata_only_changes_owned_agi_hook(self):
        source=CONFIG+'\n[notify]\nexten => s,1,AGI(/opt/original-sim-voice/push-venv/bin/python,/opt/original-sim-voice/incoming_push.py,agi-start)\n'
        updated=incoming_notifications(source)
        self.assertIn('agi-start,${PJSIP_HEADER(read,X-GSM-SIM)}',updated)
        self.assertTrue(updated.startswith(CONFIG))
        with self.assertRaises(ValueError):incoming_notifications(updated)
    def test_reapply_or_changed_routes_refuse(self):
        for value in (configure(CONFIG),CONFIG.replace('b(gsm-header^s^1(${EXTEN}))','unexpected')):
            with self.assertRaises(ValueError):configure(value)

if __name__=='__main__':unittest.main()
