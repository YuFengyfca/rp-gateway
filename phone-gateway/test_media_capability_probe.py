import unittest
from media_capability_probe import _mixer_state, _voice_capture_control
from unittest.mock import patch
import subprocess

from media_capability_probe import collect, _pcm_devices, _adb_runner


class MediaCapabilityProbeTests(unittest.TestCase):
    def test_missing_selector_requires_a_readable_control_table(self):
        for value in ['', 'permission denied', 'VBC_DSP_VOICE_CAPTURE_TYPE', 'Number of controls: 0']:
            self.assertEqual('unknown', _voice_capture_control(value)['status'])
        table = '255 BOOL 1 S_VOICE_CAP_C SWITCH                    On\n'
        self.assertEqual('absent', _voice_capture_control(table)['status'])

    def test_selector_presence_is_not_audible_route_evidence(self):
        table = '255 BOOL 1 S_VOICE_CAP_C SWITCH                    On\n'
        table += '256 ENUM 1 VBC_DSP_VOICE_CAPTURE_TYPE               DOWNLINK\n'
        result = _voice_capture_control(table)
        self.assertEqual('present', result['status'])
        self.assertFalse(result['selection_verified'])
        self.assertFalse(result['call_audio_verified'])

    def test_mixer_readback_keeps_only_route_fields_and_never_proves_audio(self):
        controls = _mixer_state('''42 ENUM 1 VBC_MUX_ADC2                             ADC_IN_DAC0
52 ENUM 1 VBC_MUX_AP01_DSP_PLY                     AP01_TO_DSP_DISABLE
255 BOOL 1 S_VOICE_CAP_C SWITCH                    On
999 INT 1 Unknown private field                   PRIVATE
kernel log PRIVATE
''')
        self.assertEqual('ADC_IN_DAC0', controls['VBC_MUX_ADC2'])
        self.assertEqual('AP01_TO_DSP_DISABLE', controls['VBC_MUX_AP01_DSP_PLY'])
        self.assertEqual(3, len(controls))
        result = collect(lambda command: '' if 'tinymix' not in command else
                         '42 ENUM 1 VBC_MUX_ADC2                             ADC_IN_DAC0')
        self.assertFalse(result['route_readback']['dsp_acceptance_verified'])
        self.assertFalse(result['route_readback']['call_audio_verified'])

    def test_pcm_parser_keeps_playback_and_capture_directions(self):
        result = _pcm_devices(
            "00-05: FE_ST_VOICE : : playback 1 : capture 1\n"
            "00-06: FE_ST_VOIP : : playback 1 : capture 1\n"
            "00-09: FE_ST_VOICE_C : : capture 1\n"
        )
        self.assertEqual([5, 6, 9], [item["device"] for item in result])
        self.assertTrue(result[0]["playback"])
        self.assertTrue(result[2]["capture"])
        self.assertFalse(result[2]["playback"])

    def test_probe_is_read_only_and_reports_missing_reverse_path(self):
        values = {
            "/proc/asound/pcm":
                "00-05: FE_ST_VOICE : : playback 1 : capture 1\n"
                "00-06: FE_ST_VOIP : : playback 1 : capture 1\n"
                "00-09: FE_ST_VOICE_C : : capture 1\n",
            "/vendor/etc/audio_pcm.xml":
                '<path name="modem_dl" device="5"/><path name="voip" device="6"/>',
            "/vendor/etc/audio_policy_configuration.xml":
                '<mixPort name="Telephony Tx"/>',
            "/vendor/etc/primary_audio_policy_configuration.xml": "",
            "/vendor/etc/audio_route.xml": '<path name="voip">ADC3</path>',
            "getprop sys.usb.config": "mtp",
            "getprop sys.usb.state": "mtp",
            "test -e /sys/class/android_usb/f_audio && echo present || echo absent": "absent",
            "getprop sys.usb.configfs 2>/dev/null; ls /config/usb_gadget 2>/dev/null": "",
            "test -e /dev/audio_pipe_voice && echo present || echo absent": "present",
            "od -An -tx1 '/sys/firmware/devicetree/base/audio_pipe_voice/sprd,channel' 2>/dev/null || echo unreadable": "00 00 00 02",
            "od -An -tx1 '/sys/firmware/devicetree/base/audio_pipe_voice/sprd,writesync' 2>/dev/null || echo unreadable": "00 00 00 00",
            "od -An -tx1 '/sys/firmware/devicetree/base/audio_pipe_voice/sprd,maxuserwritebufsize' 2>/dev/null || echo unreadable": "00 00 00 00",
        }

        def run(command):
            if command.startswith("if [ -r '"):
                path = command.split("'", 2)[1]
                return values.get(path, "") + "\n"
            return values.get(command, "")

        result = collect(run)
        self.assertEqual("no_verified_reverse_media_path", result["conclusion"])
        self.assertIn("no_runtime_voice_tx_pcm_53", result["blockers"])
        self.assertFalse(result["settings_written"])
        self.assertFalse(result["audio_objects_created"])
        self.assertEqual("2", result["audio_pipe_voice"]["channel"])
        self.assertEqual("0", result["audio_pipe_voice"]["writesync"])
        self.assertEqual("0", result["audio_pipe_voice"]["max_user_write_buf_size"])

    def test_voip_candidate_is_reported_without_claiming_audio_success(self):
        values = {key: "" for key in (
            "/vendor/etc/audio_pcm.xml",
            "/vendor/etc/audio_policy_configuration.xml",
            "/vendor/etc/primary_audio_policy_configuration.xml",
            "/vendor/etc/audio_route.xml",
            "getprop sys.usb.config", "getprop sys.usb.state",
            "getprop sys.usb.configfs 2>/dev/null; ls /config/usb_gadget 2>/dev/null",
        )}
        values.update({
            "/proc/asound/pcm": "00-06: FE_ST_VOIP : : playback 1 : capture 1",
            "test -e /sys/class/android_usb/f_audio && echo present || echo absent": "present",
            "test -e /dev/audio_pipe_voice && echo present || echo absent": "absent",
            "cat '/sys/firmware/devicetree/base/audio_pipe_voice/sprd,channel' 2>/dev/null | tr -d '\\000'": "",
            "cat '/sys/firmware/devicetree/base/audio_pipe_voice/sprd,writesync' 2>/dev/null | tr -d '\\000'": "",
            "cat '/sys/firmware/devicetree/base/audio_pipe_voice/sprd,maxuserwritebufsize' 2>/dev/null | tr -d '\\000'": "",
        })

        def run(command):
            if command.startswith("if [ -r '"):
                path = command.split("'", 2)[1]
                return values.get(path, "") + "\n"
            return values.get(command, "")

        result = collect(run)
        self.assertEqual("no_verified_reverse_media_path", result["conclusion"])
        self.assertTrue(result["audio_pcm"]["has_voip_pcm_6"])
        self.assertEqual(0, result["calls_placed"])


    def test_proc_denial_uses_nodes_without_claiming_modem_coupling(self):
        def run(command):
            if "if [ -r '/proc/asound/pcm'" in command:
                return '__CAPABILITY_PROBE_UNREADABLE__'
            if command.startswith('ls -1 /dev/snd'):
                return 'pcmC0D5p\npcmC0D5c\npcmC0D6p\npcmC0D6c\n'
            if command.startswith('if [ -r '):
                return '__CAPABILITY_PROBE_UNREADABLE__'
            return ''
        result = collect(run)
        self.assertEqual('dev_snd', result['audio_pcm']['source'])
        self.assertTrue(result['audio_pcm']['has_voip_pcm_6'])
        self.assertFalse(result['audio_pcm']['readable'])
        self.assertTrue(result['observability_limited'])
        self.assertEqual('no_verified_reverse_media_path', result['conclusion'])

    def test_transport_failure_is_not_reported_as_a_missing_node(self):
        def run(command):
            raise subprocess.TimeoutExpired('adb', 8)
        with self.assertRaises(subprocess.TimeoutExpired):
            collect(run)

    def test_root_runner_quotes_the_entire_command_and_has_a_deadline(self):
        command = "cat '/proc/asound/pcm'; ls -1 /dev/snd"
        with patch('media_capability_probe.subprocess.run', return_value=subprocess.CompletedProcess([], 0, 'ok')) as run:
            self.assertEqual('ok', _adb_runner('/fake/adb', 'owned-phone', True, 5037)(command))
        argv = run.call_args.args[0]
        self.assertEqual(['/fake/adb', '-P', '5037', '-s', 'owned-phone', 'shell'], argv[:-1])
        import shlex
        self.assertEqual(['su', '-c', command], shlex.split(argv[-1]))
        self.assertEqual(8, run.call_args.kwargs['timeout'])


if __name__ == "__main__":
    unittest.main()
