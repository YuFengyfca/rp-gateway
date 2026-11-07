"""Execute the live controller's real recovery function with isolated resources.

No phone, calls or audio. Assertions concern ordering, ownership and restoration,
not audibility. Integration is validated separately on the original device.
"""
from pathlib import Path
import os
import shlex
import subprocess
import tempfile
import unittest
import copy
from run_native_call_trial import memory_sample_inside_isolation

SOURCE = Path(__file__).with_name('native_call_audio.sh').read_text()
QUIET = SOURCE[SOURCE.index('quiet_restore() {'):SOURCE.index('route_value_valid() {')]
RECOVER = SOURCE[SOURCE.index('recover() {'):SOURCE.index('\nif [ "$mode" = --preflight ]')]
RETIRE = SOURCE[SOURCE.index('retire_previous_boot() {'):SOURCE.index('\nbootstrap_lock()')]

# Fixed Android mksh print signature used by this controller. The host shell
# lacks that builtin; formatting itself is separately byte-tested on Android.
ANDROID_PRINT_SHIM = "print() { [ \"$#\" = 3 ] && [ \"$1\" = -r ] && [ \"$2\" = -- ] || return 3;printf '%s\\n' \"$3\"; }\n"

def controller_shell(arguments, **kwargs):
    arguments = list(arguments)
    if arguments[:2] == ['/bin/sh', '-c']:
        arguments[2] = ANDROID_PRINT_SHIM + arguments[2]
    else:
        # Only the fixture created by this suite is edited, never a controller
        # or another caller's file. Keep its argv/process semantics unchanged.
        assert len(arguments) == 2 and arguments[0] == '/bin/sh'
        fixture = Path(arguments[1]).resolve()
        assert fixture.name == 'fixture.sh' and str(fixture).startswith(str(Path(tempfile.gettempdir()).resolve()) + '/')
        fixture.write_text(ANDROID_PRINT_SHIM + fixture.read_text())
    return subprocess.run(arguments, **kwargs)


class PhysicalCodecReadChecks(unittest.TestCase):
    def run_read(self, text, target='mic', missing=False):
        function = SOURCE[SOURCE.index('codec_read() {'):SOURCE.index('register_read() {')]
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder)/'codec'
            if not missing:
                fixture.write_text(text)
            function = function.replace('/proc/asound/card0/sprd-codec', shlex.quote(str(fixture)))
            return controller_shell(['/bin/sh', '-c', function+'\ncodec_read '+shlex.quote(target)],
                                  text=True, capture_output=True, timeout=5)

    def test_read_exact_analog_register_and_column_as_decimal(self):
        for value in (0, 1, 3, 15, 16, 64, 255, 4095, 4096, 65520, 65535):
            text = ('codec digital part\n0x0070 | 0x0000 0x0000 0xffff 0x0000\n'
                    'codec analog part\n'
                    f'0x0070 | 0x1111 0x2222 0x{value:04x} 0x3333\n'
                    f'0x00a0 | 0x1111 0x2222 0x3333 0x{value:04x}\n')
            for target in ('mic', 'pa'):
                result = self.run_read(text, target)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, str(value)+'\n')

    def test_malformed_missing_or_nonanalog_value_never_becomes_zero(self):
        for value in ('', '0', '0x0', '0x00000', '0xfffff', '0xFFFF', '0x00gg', '-1', 'NaN', '0x12;3'):
            for target, row, column in [('mic', '0x0070', 2), ('pa', '0x00a0', 3)]:
                values = ['0x0000']*4
                values[column] = value
                text = 'codec analog part\n'+row+' | '+' '.join(values)+'\n'
                result = self.run_read(text, target)
                self.assertNotEqual(result.returncode, 0, text)
                self.assertEqual(result.stdout, '')
        for text in ('', 'codec digital part\n0x0070 | 0x0000 0x0000 0x0000 0x0000\n',
                     'codec analog part\n0x0080 | 0x0000 0x0000 0x0000 0x0000\n'):
            self.assertNotEqual(self.run_read(text).returncode, 0)
        self.assertNotEqual(self.run_read('', missing=True).returncode, 0)
        self.assertEqual(self.run_read('', target='unreviewed-register').returncode, 3)


class PreviousBootLeaseFixture:
    """Real rename/archive behavior against a disposable filesystem."""
    attempt = 'a' * 32
    previous = '00000000-0000-4000-8000-000000000001'
    current = '00000000-0000-4000-8000-000000000002'

    def __init__(self, folder):
        self.root = Path(folder)
        self.lock = self.root / 'lock'
        self.stage = self.root / 'stages' / self.attempt
        for directory in (self.lock, self.stage, self.root / 'modules'):
            directory.mkdir(parents=True, mode=0o700)
        for directory in (self.lock, self.stage):
            (directory / 'owner').write_text(self.attempt + '\n')
            (directory / 'boot-id').write_text(self.previous + '\n')
        for pcm in ('pcm6c', 'pcm6p', 'pcm16c'):
            node = self.root / 'asound/card0' / pcm / 'sub0'
            node.mkdir(parents=True)
            (node / 'status').write_text('closed\n')
        (self.root / 'asound/card0/id').write_text('sprdphonesc2730\n')

    def run(self, current=None):
        function = RETIRE.replace('/data/local/tmp/original-sim-native-voice/', str(self.root / 'stages') + '/')
        function = function.replace('/sys/module/', str(self.root / 'modules') + '/')
        function = function.replace('/proc/asound/', str(self.root / 'asound') + '/')
        q = shlex.quote
        script = f'''set -eu
lock={q(str(self.lock))}
private_root_directory() {{ [ -d "$1" ] && [ ! -L "$1" ]; }}
private_root_file() {{ [ -f "$1" ] && [ ! -L "$1" ]; }}
boot_read() {{ printf '%s\\n' {q(current or self.current)}; }}
boot_valid() {{ printf '%s\\n' "$1" | grep -Eq '^[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}}$'; }}
pcm_is() {{ IFS= read -r line < "$1";[ "$line" = "$2" ]; }}
phase() {{ printf '%s\\n' "$1"; }}
{function}
retire_previous_boot
'''
        return controller_shell(['/bin/sh', '-c', script], capture_output=True, text=True, timeout=5)


class PreviousBootLeaseChecks(unittest.TestCase):
    def test_verified_new_boot_archives_lease_without_claiming_audio_restored(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture = PreviousBootLeaseFixture(folder)
            result = fixture.run()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(fixture.lock.exists())
            self.assertEqual((fixture.stage/'retired-lock/owner').read_text().strip(), fixture.attempt)
            self.assertIn('"audioStateRestored":false', (fixture.stage/'reboot-retirement.json').read_text())
            self.assertFalse((fixture.stage/'restored').exists())

    def test_same_boot_never_retires_an_active_or_unconfirmed_owner(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture = PreviousBootLeaseFixture(folder)
            self.assertEqual(fixture.run(current=fixture.previous).returncode, 3)
            self.assertTrue(fixture.lock.exists())

    def test_partial_or_legacy_lease_without_boot_identity_is_preserved(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture = PreviousBootLeaseFixture(folder)
            (fixture.lock/'boot-id').unlink()
            self.assertEqual(fixture.run().returncode, 3)
            self.assertTrue(fixture.lock.exists())

    def test_present_module_or_open_endpoint_preserves_lease(self):
        for resource in ('module', 'endpoint'):
            with self.subTest(resource=resource), tempfile.TemporaryDirectory() as folder:
                fixture = PreviousBootLeaseFixture(folder)
                if resource == 'module':
                    (fixture.root/'modules/original_sim_call').mkdir()
                else:
                    (fixture.root/'asound/card0/pcm16c/sub0/status').write_text('state: RUNNING\n')
                self.assertEqual(fixture.run().returncode, 3)
                self.assertTrue(fixture.lock.exists())

    def test_symlink_and_mismatched_stage_never_get_archived(self):
        for mismatch in ('owner', 'symlink', 'boot'):
            with self.subTest(mismatch=mismatch), tempfile.TemporaryDirectory() as folder:
                fixture = PreviousBootLeaseFixture(folder)
                if mismatch == 'owner':
                    (fixture.stage/'owner').write_text('b'*32+'\n')
                elif mismatch == 'boot':
                    (fixture.stage/'boot-id').write_text(fixture.current+'\n')
                else:
                    (fixture.stage/'boot-id').unlink()
                    (fixture.stage/'boot-id').symlink_to(fixture.lock/'boot-id')
                self.assertEqual(fixture.run().returncode, 3)
                self.assertTrue(fixture.lock.exists())

    def test_existing_archive_is_not_nested_or_overwritten(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture = PreviousBootLeaseFixture(folder)
            (fixture.stage/'retired-lock').mkdir()
            (fixture.stage/'retired-lock/evidence').write_text('keep')
            self.assertEqual(fixture.run().returncode, 3)
            self.assertEqual((fixture.stage/'retired-lock/evidence').read_text(), 'keep')
            self.assertTrue(fixture.lock.exists())


class MemorySampleAlignmentChecks(unittest.TestCase):
    def setUp(self):
        self.sample={'window':{'startedAtMs':1001000,'endedAtMs':1009000},
            'clock':{'sentAtMs':1000000,'receivedAtMs':1000100,'deviceUptimeMs':200000},
            'sample':{'frames':128000,'rate':16000,'channels':1,'durationMs':8000}}
        self.isolation={'startedUptimeSeconds':200,'endedUptimeSeconds':210}

    def test_entire_sample_is_inside_the_verified_interval(self):
        self.assertTrue(memory_sample_inside_isolation(self.sample,self.isolation))

    def test_partial_start_or_end_overlap_is_not_evidence(self):
        for field, value in (('startedUptimeSeconds',201),('endedUptimeSeconds',208.99)):
            isolation=copy.deepcopy(self.isolation);isolation[field]=value
            self.assertFalse(memory_sample_inside_isolation(self.sample,isolation))

    def test_unbounded_clock_and_missing_actual_audio_frames_are_rejected(self):
        sample=copy.deepcopy(self.sample);sample['clock']['receivedAtMs']=1001100
        self.assertFalse(memory_sample_inside_isolation(sample,self.isolation))
        sample=copy.deepcopy(self.sample);sample['sample']['frames']=0
        self.assertFalse(memory_sample_inside_isolation(sample,self.isolation))


class RecoveryFixture:
    def __init__(self, folder):
        self.root = Path(folder)
        self.stage = self.root / 'stage'
        self.lock = self.root / 'lock'
        self.parameters = self.root / 'module/parameters'
        for directory in (self.stage, self.lock, self.parameters):
            directory.mkdir(parents=True, mode=0o700)
        self.put('lock/owner', 'test')
        self.put('lock/boot-id', '00000000-0000-4000-8000-000000000001')
        self.put('stage/boot-id', '00000000-0000-4000-8000-000000000001')
        self.put('boot-id', '00000000-0000-4000-8000-000000000001')
        self.put('module/refcnt', '0')
        self.put('capture-state', 'closed')
        self.put('register', '0')
        self.put('stage/register-original', '3')
        self.put('stage/controls-changed', '')
        self.put('stage/forwarding-ready', 'test')
        self.put('stage/original-VBC_MUX_ADC0_SOURCE', 'ADC_SOURCE_IIS')
        self.put('stage/original-VBC_MUX_ADC0', 'ADC_IN_IIS0_ADC')
        self.put('stage/original-VBC_MUX_AUDRCD01', 'AUDRCD_IN_ADC0')
        self.put('stage/original-VBC_MUX_AP01_DSP_RCD', 'AP01_TO_DSP_DISABLE')
        self.put('stage/original-VBC_DUMP_POS', 'DUMP_POS_DAC0_E')

    def put(self, path, value):
        (self.root / path).write_text(value + '\n')

    def run(self, **overrides):
        function = RECOVER.replace('/proc/asound/card0/pcm16c/sub0/status', str(self.root / 'capture-state'))
        function = function.replace('/sys/module/$module/refcnt', str(self.root / 'module/refcnt'))
        function = function.replace('/system/bin/tinymix', 'tinymix').replace('/system/bin/rmmod', 'rmmod')
        function = function.replace('/system/bin/app_process', 'app_process')
        q = shlex.quote
        script = f'''set -eu
directory={q(str(self.stage))};lock={q(str(self.lock))};parameters={q(str(self.parameters))}
module=original_sim_call;attempt=test;root={q(str(self.root))}
control_names='VBC_MUX_ADC0_SOURCE VBC_MUX_ADC0 VBC_MUX_AUDRCD01 VBC_MUX_AP01_DSP_RCD VBC_DUMP_POS'
lock_owned() {{ [ "${{FOREIGN_LOCK:-0}}" = 0 ]; }}
stage_owned() {{ return 0; }}
private_root_directory() {{ [ -d "$1" ] && [ ! -L "$1" ]; }}
private_root_file() {{ [ -f "$1" ] && [ ! -L "$1" ]; }}
boot_read() {{ cat "$root/boot-id"; }}
process_start() {{ echo 100; }}
process_is() {{ [ "${{RESTORER_LIVE:-0}}" = 1 ]; }}
capture_owned() {{ [ "${{CAPTURE_LIVE:-0}}" = 1 ] || return 1;capture_pid=987;capture_start=100; }}
kill() {{ echo "capture-stop" >> "$root/actions";echo closed > "$root/capture-state"; }}
module_owned() {{ [ "${{FOREIGN_MODULE:-0}}" = 0 ]; }}
pa_read() {{ cat "$root/pa-register"; }}
pa_write() {{ echo "$1" > "$root/pa-register";echo "pa=$1" >> "$root/actions"; }}
{QUIET}
stop_active_watcher() {{ [ "${{WATCHER_STUCK:-0}}" = 0 ]; }}
register_read() {{ cat "$root/register"; }}
register_write() {{ echo "$1" > "$root/register";echo "register=$1" >> "$root/actions"; }}
route_value_valid() {{ case "$2" in INVALID)return 3;;*)return 0;;esac; }}
route_read() {{ cat "$root/control-$1"; }}
app_process() {{ printf '%s\\n' "$CALL_STATE"; }}
tinymix() {{ [ "${{FAIL_CONTROL:-none}}" != "$1" ] || return 3;echo "$1=$2" >> "$root/actions";echo "$2" > "$root/control-$1"; }}
rmmod() {{ echo unload >> "$root/actions";rmdir "$parameters"; }}
phase() {{ echo "$1" >> "$root/actions"; }}
sleep() {{ :; }}
{function}
if recover;then exit 0;else exit 3;fi
'''
        path = self.root / 'fixture.sh'
        path.write_text(script)
        result = controller_shell(['/bin/sh', str(path)], capture_output=True, text=True,
                                env={**os.environ, 'CALL_STATE':'{"current_call_state":"IDLE"}', **overrides}, timeout=5)
        actions = (self.root/'actions').read_text().splitlines() if (self.root/'actions').exists() else []
        return result, actions


class NativeCallLifetimeChecks(unittest.TestCase):
    def test_uncertain_watcher_shutdown_cannot_release_recovery_ownership(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture=RecoveryFixture(folder)
            result,actions=fixture.run(WATCHER_STUCK='1')
            self.assertEqual(result.returncode,3,result.stderr)
            self.assertTrue(fixture.lock.exists())
            self.assertFalse((fixture.stage/'restored').exists())
            self.assertNotIn('native-call-restored',actions)

    def test_handset_quiet_restores_only_owned_amplifier_bit(self):
        for original in (0, 64):
            with tempfile.TemporaryDirectory() as folder:
                fixture=RecoveryFixture(folder)
                fixture.put('stage/pa-original-bit',str(original))
                fixture.put('pa-register','32771')
                result,actions=fixture.run()
                self.assertEqual(result.returncode,0,result.stderr)
                self.assertEqual((fixture.root/'pa-register').read_text().strip(),str(32771|original))
                self.assertIn('pa='+str(32771|original),actions)
                self.assertFalse(fixture.lock.exists())

    def test_corrupt_amplifier_snapshot_retains_recovery_ownership(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture=RecoveryFixture(folder)
            fixture.put('stage/pa-original-bit','255')
            fixture.put('pa-register','32771')
            result,actions=fixture.run()
            self.assertEqual(result.returncode,3)
            self.assertTrue(fixture.lock.exists())
            self.assertEqual((fixture.root/'pa-register').read_text().strip(),'32771')
            self.assertFalse((fixture.stage/'restored').exists())

    def test_previous_boot_never_replays_saved_audio_controls(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture = RecoveryFixture(folder)
            fixture.put('boot-id', '00000000-0000-4000-8000-000000000002')
            result, actions = fixture.run()
            self.assertEqual(result.returncode, 3)
            self.assertEqual(actions, [])
            self.assertTrue(fixture.lock.exists())

    def test_old_restored_marker_does_not_authorize_new_boot_cleanup(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture = RecoveryFixture(folder)
            fixture.put('stage/restored', 'test')
            fixture.put('boot-id', '00000000-0000-4000-8000-000000000002')
            result, actions = fixture.run()
            self.assertEqual(result.returncode, 3)
            self.assertEqual(actions, [])
            self.assertTrue(fixture.lock.exists())

    def test_process_start_parser_handles_embedded_parentheses_and_pid_reuse(self):
        with tempfile.TemporaryDirectory() as folder:
            source=SOURCE[SOURCE.index('process_start() {'):SOURCE.index('\npcm_is()')]
            path=Path(folder)/'stat'
            fields=['S']+[str(i) for i in range(1,35)];fields[19]='987654'
            path.write_text('123 (name ) with spaces) '+' '.join(fields)+'\n')
            source=source.replace('/proc/"$1"/stat',shlex.quote(str(path)))
            result=controller_shell(['/bin/sh','-c',source+'\nprocess_is 123 987654 && ! process_is 123 12345'],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)


class BuiltinIdentityChecks(unittest.TestCase):
    def test_pcm_owner_reader_rejects_partial_or_ambiguous_records(self):
        function=SOURCE[SOURCE.index('pcm_owner_read() {'):SOURCE.index('uplink_owned() {')]
        valid='state: OPEN\nowner_pid   : 12345\ntrigger_time: 0.000\n'
        cases=[(valid,True),('state: OPEN\ntrigger_time: 0.000\n',False),
               (valid+'owner_pid : 12345\n',False),(valid.replace('OPEN','RUNNING'),False),
               (valid.replace('12345','123x'),False),(valid.replace('12345','0'),False),
               (valid.replace('12345','99999999'),False),('metadata\n'+valid,False),
               ('state: OPEN\nowner_pid : 12345',False)]
        with tempfile.TemporaryDirectory() as folder:
            file=Path(folder)/'status'
            for text,accepted in cases:
                file.write_text(text)
                result=controller_shell(['/bin/sh','-c',function+'\npcm_owner_read '+shlex.quote(str(file))+' OPEN && test "$pcm_owner_value" = 12345'],capture_output=True,text=True)
                self.assertEqual(result.returncode==0,accepted,(text,result.stderr))

    def test_nul_padded_name_does_not_accept_extra_arguments(self):
        functions=SOURCE[SOURCE.index('uid_matches() {'):SOURCE.index('\nlock_owned()')]
        with tempfile.TemporaryDirectory() as folder:
            file=Path(folder)/'cmdline'
            for raw,accepted in [(b'com.callagent.gateway\0\0',True),(b'com.callagent.gateway',True),(b'com.callagent.gateway\0other\0',False),(b'com.callagent.gateway.other\0',False),(b'',False)]:
                file.write_bytes(raw)
                result=controller_shell(['/bin/sh','-c',functions+'\ncommand_matches '+shlex.quote(str(file))],capture_output=True,text=True)
                self.assertEqual(result.returncode==0,accepted,(raw,result.stderr))

    def test_native_helper_argv_is_complete_and_exact(self):
        functions=SOURCE[SOURCE.index('command_line_is() {'):SOURCE.index('app_owned() {')]
        with tempfile.TemporaryDirectory() as folder:
            file=Path(folder)/'cmdline'
            valid=b'/owned/helper\0--socket\0'+b'1\0'
            for raw,accepted in [(valid,True),(valid+b'\0',True),(valid+b'other\0',False),(valid[:-1],False),(valid.replace(b'owned',b'foreign'),False),(b'',False)]:
                file.write_bytes(raw)
                result=controller_shell(['/bin/sh','-c',functions+'\ncommand_line_is '+shlex.quote(str(file))+' /owned/helper --socket 1'],capture_output=True,text=True)
                self.assertEqual(result.returncode==0,accepted,(raw,result.stderr))

    def test_enum_reader_rejects_missing_or_invalid_selection(self):
        function=SOURCE[SOURCE.index('route_read() {'):SOURCE.index('register_read() {')].replace('/system/bin/tinymix','tinymix')
        for text,expected in [('VBC: >ADC_IN_DAC1 OTHER','ADC_IN_DAC1'),('VBC: OTHER >ADC_IN_DAC1','ADC_IN_DAC1'),('VBC: ADC_IN_DAC1',None),('VBC: >bad',None),('VBC: >',None)]:
            script='tinymix() { printf \'%s\\n\' "$FIXTURE"; }\n'+function+'\nroute_read VBC'
            result=controller_shell(['/bin/sh','-c',script],capture_output=True,text=True,env={**os.environ,'FIXTURE':text})
            self.assertEqual(result.returncode==0,expected is not None,(text,result.stderr))
            if expected:self.assertEqual(result.stdout.strip(),expected)

    def test_all_four_uids_and_duplicate_lines_are_checked(self):
        functions=SOURCE[SOURCE.index('uid_matches() {'):SOURCE.index('\nlock_owned()')]
        with tempfile.TemporaryDirectory() as folder:
            file=Path(folder)/'status'
            valid='Uid:\t10145\t10145\t10145\t10145\n'
            for text,accepted in [(valid,True),(valid.replace('10145','0',1),False),(valid+valid,False),('Name: unrelated\n',False),(valid.rstrip()+' extra\n',False)]:
                file.write_text(text)
                result=controller_shell(['/bin/sh','-c',functions+'\nuid_matches '+shlex.quote(str(file))],capture_output=True,text=True)
                self.assertEqual(result.returncode==0,accepted,(text,result.stderr))


class BatchedRouteSnapshotChecks(unittest.TestCase):
    names = ['VBC_MUX_ADC0_SOURCE', 'VBC_MUX_ADC0', 'VBC_MUX_AUDRCD01',
             'VBC_MUX_AP01_DSP_RCD', 'VBC_DUMP_POS']
    values = ['ADC_SOURCE_IIS', 'ADC_IN_IIS0_ADC', 'AUDRCD_IN_ADC0',
              'AP01_TO_DSP_DISABLE', 'DUMP_POS_DAC0_E']

    def run_snapshot(self, text, expected, command_failure=False):
        function = SOURCE[SOURCE.index('route_value_valid() {'):SOURCE.index('active() {')]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            fixture = root/'fixture'
            fixture.write_text(text)
            helper = root/'voice_route_control'
            helper.write_text('#!/bin/sh\n[ "$#" = 6 ] && [ "$1" = --get-batch ] || exit 3\n' +
                              'cat ' + shlex.quote(str(fixture)) + '\nexit ' + ('1' if command_failure else '0') + '\n')
            helper.chmod(0o700)
            script = 'set -eu\ndirectory=' + shlex.quote(folder)
            script += '\ncontrol_names=' + shlex.quote(' '.join(self.names))
            result = controller_shell(['/bin/sh', '-c', script + '\n' + function + '\nsnapshot_routes'],
                                      text=True, capture_output=True)
            self.assertEqual(result.returncode == 0, expected, result.stderr)
            if expected:
                self.assertEqual([(root/('original-'+name)).read_text().strip()
                                  for name in self.names], self.values)
            self.assertFalse((root/'controls-changed').exists())

    def test_exact_ordered_route_helper_results_are_snapshotted(self):
        rows = [f'{name} {value}\n' for name,value in zip(self.names,self.values)]
        self.run_snapshot(''.join(rows), True)

    def test_missing_duplicate_reordered_extra_value_and_command_error_reject(self):
        # ALSA type/count/enum identity is checked by the real C helper's suite;
        # this shell layer validates its ordered five-line protocol and errors.
        rows = [f'{name} {value}\n' for name,value in zip(self.names,self.values)]
        good = ''.join(rows)
        for text in [good.replace(rows[0], ''), good + rows[0], ''.join(reversed(rows)),
                     good.replace('ADC_SOURCE_IIS', 'INVALID'),
                     good.replace('ADC_SOURCE_IIS', 'ADC_SOURCE_IIS EXTRA'),
                     good + 'UNEXPECTED VALUE\n', '']:
            with self.subTest(text=text): self.run_snapshot(text, False)
        self.run_snapshot(good, False, command_failure=True)


class ActiveWatcherControllerChecks(unittest.TestCase):
    def test_completed_reader_publication_is_rechecked_after_lifetime_change(self):
        functions=SOURCE[SOURCE.index('read_active_snapshot() {'):SOURCE.index('recover() {')]
        valid='{"call_active_verified":true,"active_wait_completed":true,"verified_elapsed_ms":99990}\n'
        with tempfile.TemporaryDirectory() as folder:
            output=Path(folder)/'active-state.json'
            for mode,expected in [('running',0),('exited-published',0),('zombie-published',0),
                                  ('exited-empty',3),('exited-partial',3),('exited-malformed',3),
                                  ('foreign-published',3)]:
                output.write_text('')
                published=valid if 'published' in mode else valid.rstrip('\n') if mode=='exited-partial' else 'bad\n' if mode=='exited-malformed' else ''
                code='directory='+shlex.quote(folder)+'\n'+functions+'\n'
                code+='read_active_snapshot;[ "$?" = 1 ] || exit 9\n'
                code+='active_watcher_owned() { printf %s '+shlex.quote(published)+' > "$directory/active-state.json"; '
                if mode=='running':code+='process_state_value=S;return 0;'
                elif mode=='zombie-published':code+='process_state_value=Z;return 0;'
                elif mode=='foreign-published':code+='return 3;'
                else:code+='return 1;'
                code+=' }\nactive_wait_running_or_completed'
                result=controller_shell(['/bin/sh','-c',code],capture_output=True,text=True)
                self.assertEqual(result.returncode,expected,(mode,result.stderr))

    def test_snapshot_requires_complete_valid_and_fresh_record(self):
        functions=SOURCE[SOURCE.index('read_active_snapshot() {'):SOURCE.index('recover() {')]
        valid='{"call_active_verified":true,"active_wait_completed":true,"verified_elapsed_ms":%s}'
        with tempfile.TemporaryDirectory() as folder:
            file=Path(folder)/'active-state.json'
            for raw,expected in [(valid%'99990'+'\n',0),(valid%'100009'+'\n',0),(valid%'98900'+'\n',1),(valid%'100050'+'\n',1),(valid%'99990',1),(valid%'abc'+'\n',3),(valid%'099990'+'\n',3),(valid%('9'*16)+'\n',3),('{"call_active_verified":false}\n',3)]:
                file.write_text(raw)
                script='directory='+shlex.quote(folder)+'\nuptime_read() { uptime_cs=10000; }\n'+functions+'\nread_active_snapshot || exit $?\nactive_snapshot_fresh'
                result=controller_shell(['/bin/sh','-c',script],capture_output=True,text=True)
                self.assertEqual(result.returncode,expected,(raw,result.stderr))

    def test_watcher_cleanup_checks_lifetime_uid_and_cancellation(self):
        functions=SOURCE[SOURCE.index('active_watcher_owned() {'):SOURCE.index('read_active_snapshot() {')]
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder)/'active-watcher-process').write_text('321 100\n')
            for mode,expected,killed in [('normal',0,True),('reused',0,False),('foreign_uid',3,False),('stuck',3,True),('zombie',0,True)]:
                script='''directory=FOLDER
mode=MODE;alive=1
private_root_file() { return 0; }
process_is() { process_state_value=S;[ "$mode" != zombie ] || process_state_value=Z;[ "$mode" != reused ] && [ "$1:$2" = 321:100 ] && [ "$alive" = 1 ]; }
uid_matches() { [ "$2" = 0 ] && [ "$mode" != foreign_uid ]; }
kill() { echo killed;[ "$mode" = stuck ] || alive=0; }
wait() { :; }
sleep() { :; }
'''.replace('FOLDER',shlex.quote(folder)).replace('MODE',mode)+functions+'\nstop_active_watcher'
                result=controller_shell(['/bin/sh','-c',script],capture_output=True,text=True)
                self.assertEqual(result.returncode,expected,(mode,result.stderr))
                self.assertEqual('killed' in result.stdout,killed,mode)

    def test_both_independent_waiters_are_reaped_and_foreign_identity_is_retained(self):
        functions=SOURCE[SOURCE.index('active_watcher_owned() {'):SOURCE.index('read_active_snapshot() {')]
        with tempfile.TemporaryDirectory() as folder:
            for name,pid in [('active-watcher-process',321),('capture-active-watcher-process',654)]:
                (Path(folder)/name).write_text(str(pid)+' 100\n')
            for foreign in [False,True]:
                script='''directory=FOLDER
foreign=FOREIGN;first=1;second=1
private_root_file() { return 0; }
process_is() { process_state_value=S;[ "$2" = 100 ] && { [ "$1:$first" = 321:1 ] || [ "$1:$second" = 654:1 ]; }; }
uid_matches() { [ "$2" = 0 ] && { [ "$foreign" = 0 ] || [ "$watcher_pid" != 321 ]; }; }
kill() { echo "killed=$2";case "$2" in 321)first=0;;654)second=0;;*)return 3;;esac; }
wait() { echo "reaped=$1"; }
sleep() { :; }
'''.replace('FOLDER',shlex.quote(folder)).replace('FOREIGN','1' if foreign else '0')+functions+'\nstop_active_watcher'
                result=controller_shell(['/bin/sh','-c',script],capture_output=True,text=True)
                self.assertEqual(result.returncode,3 if foreign else 0,result.stderr)
                self.assertIn('killed=654',result.stdout);self.assertIn('reaped=654',result.stdout)
                self.assertEqual('killed=321' in result.stdout,not foreign)


class NativeCallRecoveryChecks(unittest.TestCase):
    def test_unchanged_adc_selection_does_not_claim_hal_idle_restoration(self):
        block=SOURCE[SOURCE.index('digital_original=$(fast_route_read'):SOURCE.index('phase native-call-dsp-configured')]
        self.assertIn('digital_original=',block)
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            for value in ['ADC','DMIC']:
                # Execute the real selection block using a shell function fixture.
                script='phase() { :; }\ndirectory='+shlex.quote(folder)+'\nfast_route_read() { echo "${FIXTURE_SELECTION:-ADC}"; }\nfast_route_set() { echo "$2" > "$directory/selected"; FIXTURE_SELECTION="$2"; }\nselect_input() {\n'+block+'\n}\nselect_input'
                result=controller_shell(['/bin/sh','-c',script],env={**os.environ,'FIXTURE_SELECTION':value},capture_output=True,text=True)
                self.assertEqual(result.returncode,0,result.stderr)
                self.assertEqual((root/'digital-adc-original').exists(),value!='ADC')
                if (root/'digital-adc-original').exists():(root/'digital-adc-original').unlink()

    def test_active_reapply_preserves_original_route_and_microphone_snapshot(self):
        function=SOURCE[SOURCE.index('prepare_capture_routes() {'):SOURCE.index('active_watcher_owned() {')]
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            (root/'status').write_text('closed\n')
            function=function.replace('/proc/asound/card0/pcm*c/sub0/status',str(root/'status')).replace('/system/bin/tinymix','tinymix')
            script='''set -eu
directory=FOLDER;assets=FOLDER;routes_prepared=0;routes_snapshotted=0
app_owned() { return 0; }
active() { return 0; }
pcm_is() { IFS= read -r value < "$1";[ "$value" = "$2" ]; }
snapshot_routes() { echo snapshot >> "$directory/actions";echo ADC_SOURCE_IIS > "$directory/original-VBC_MUX_ADC0_SOURCE"; }
fast_on() { [ "$1" != 'S_VBC_DUMP SWITCH' ]; }
phase() { :; }
quiet_enforce() { :; }
fast_route_read() { if [ "$1" = 'S_VBC_DUMP SWITCH' ];then echo Off;elif [ "$1" = 'Digital ADC1 In Sel' ];then echo ADC;else cat "$directory/digital";fi; }
register_read() { cat "$directory/register"; }
register_write() { echo "$1" > "$directory/register"; }
fast_route_set() { if [ "$1" = 'Digital ADC In Sel' ];then echo "$2" > "$directory/digital";fi; }
'''.replace('FOLDER',shlex.quote(folder))+function+'''
echo 3 > "$directory/register";echo DMIC > "$directory/digital"
prepare_capture_routes
# Model a HAL reconfiguration between DIALING and ACTIVE.
echo 3 > "$directory/register";echo DAC > "$directory/digital"
prepare_capture_routes
'''
            result=controller_shell(['/bin/sh','-c',script],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual((root/'actions').read_text(),'snapshot\n')
            self.assertEqual((root/'register-original').read_text(),'3\n')
            self.assertEqual((root/'digital-adc-original').read_text(),'DMIC\n')
            self.assertEqual((root/'register').read_text(),'0\n')
            self.assertEqual((root/'digital').read_text(),'ADC\n')

    def test_digital_microphone_selector_is_restored_after_native_endpoints_close(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture=RecoveryFixture(folder)
            fixture.put('stage/digital-adc-original','DMIC')
            result,actions=fixture.run()
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertLess(actions.index('unload'),actions.index('Digital ADC In Sel=DMIC'))
            self.assertFalse(fixture.lock.exists())

    def test_normal_release_closes_pcm_then_unloads_before_route_restoration(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture=RecoveryFixture(folder)
            result, actions=fixture.run(CAPTURE_LIVE='1')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertLess(actions.index('capture-stop'), actions.index('unload'))
            self.assertLess(actions.index('unload'), actions.index('VBC_MUX_ADC0_SOURCE=ADC_SOURCE_IIS'))
            self.assertIn('register=0', actions)
            self.assertFalse(fixture.lock.exists())
            self.assertTrue((fixture.stage/'restored').exists())
            self.assertFalse((fixture.stage/'forwarding-ready').exists())

    def test_active_call_restores_saved_microphone_bits(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture=RecoveryFixture(folder)
            result, actions=fixture.run(CALL_STATE='{"call_active_verified":true}')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('register=3', actions)

    def test_capture_stuck_refuses_control_restoration_and_keeps_ownership(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture=RecoveryFixture(folder);fixture.put('capture-state', 'state: RUNNING')
            result, actions=fixture.run()
            self.assertEqual(result.returncode, 3)
            self.assertTrue(fixture.lock.exists())
            self.assertFalse((fixture.stage/'restored').exists())
            self.assertFalse(any(line.startswith('VBC_') for line in actions))

    def test_foreign_module_never_unloaded(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture=RecoveryFixture(folder)
            result, actions=fixture.run(FOREIGN_MODULE='1')
            self.assertEqual(result.returncode, 3)
            self.assertNotIn('unload', actions)
            self.assertTrue(fixture.lock.exists())

    def test_referenced_module_never_force_unloaded(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture=RecoveryFixture(folder);fixture.put('module/refcnt', '1')
            result, actions=fixture.run()
            self.assertEqual(result.returncode, 3)
            self.assertNotIn('unload', actions)
            self.assertFalse(any(line.startswith('VBC_') for line in actions))

    def test_control_write_failure_never_marks_recovered(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture=RecoveryFixture(folder)
            result, actions=fixture.run(FAIL_CONTROL='VBC_MUX_ADC0_SOURCE')
            self.assertEqual(result.returncode, 3)
            self.assertFalse((fixture.stage/'restored').exists())
            self.assertTrue(fixture.lock.exists())

    def test_concurrent_live_restorer_is_not_overridden(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture=RecoveryFixture(folder);(fixture.stage/'restoring').mkdir(mode=0o700)
            fixture.put('stage/restoring/owner', '123 456')
            result, actions=fixture.run(RESTORER_LIVE='1')
            self.assertEqual(result.returncode, 3)
            self.assertEqual(actions, [])

    def test_dead_restorer_can_be_recovered_by_independent_guard(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture=RecoveryFixture(folder);(fixture.stage/'restoring').mkdir(mode=0o700)
            fixture.put('stage/restoring/owner', '123 456')
            result, actions=fixture.run()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('native-call-restored', actions)


if __name__ == '__main__':
    unittest.main()
