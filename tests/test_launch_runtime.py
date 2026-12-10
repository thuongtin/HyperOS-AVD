"""Consolidated unit tests for OS4 launch runtime:
boot migration, optional patch outcomes, and userdata initialization.
"""
from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parents[1]
ROOT = REPO
sys.path.insert(0, str(REPO / 'scripts'))

import apply_boot_service_fix as boot
import apply_native_compat as native
import host_platform
import launch
import os4_defaults
from patch_outcome import UnsupportedPatch
from userdata_resize import OfflineBackupRequiredError, OpaqueFilesystemError



# --- tests/test_launch_boot_migration.py ---

'Keep optional legacy module migration ordered and local during initialization.'

STATE_QUERY = ('getprop init.svc.hypsys_system; getprop sys.boot_completed; getprop ro.hw_timeout_multiplier; '
               'getprop pm.dexopt.boot-after-ota; getprop pm.dexopt.boot-after-mainline-update; '
               'getprop persist.sys.disable_rescue')
TUNE_COMMANDS = ['/data/adb/ksu/bin/resetprop -n ro.hw_timeout_multiplier 30',
                 '/data/adb/ksu/bin/resetprop -n pm.dexopt.boot-after-ota skip',
                 '/data/adb/ksu/bin/resetprop -n pm.dexopt.boot-after-mainline-update skip',
                 '/data/adb/ksu/bin/resetprop -n persist.sys.disable_rescue true']
PAUSE_COMMANDS = ['stop hypsys_system', host_platform.boot_monitor_restore()]
FRAMEWORK_QUERY = 'service check activity; service check package; service check settings'


class LaunchBootMigrationTests(unittest.TestCase):

    def initialize(self, supported=True, failure=None, slow_polls=0, software_emulation=False,
                   setup_failures=0, uptimes=(), native_failures=0, framework_failures=0,
                   frameworks=()):
        order = []
        config = {'name': 'Any_Renamed_AVD', 'port': 5590}
        slow = [slow_polls]
        monitor = {'state': 'running', 'multiplier': ''}
        failures = [setup_failures]
        native_left = [native_failures]
        framework_left = [framework_failures]
        clock = iter(uptimes)
        pids = iter(frameworks)

        def adb(_config, *arguments, **_kwargs):
            command = arguments[-1]
            if command == 'getprop sys.boot_completed' and slow[0]:
                slow[0] -= 1
                raise subprocess.TimeoutExpired(['adb'], 15)
            if command == 'cat /proc/uptime':
                value = next(clock, 600.0)
                if value is None:
                    return Mock(returncode=1, stdout='', stderr='device offline')
                return Mock(returncode=0, stdout=f'{value} 1.0\n', stderr='')
            if 'feature set selinux_hide' in command and failures[0]:
                failures[0] -= 1
                order.append('setup-interrupted')
                monitor.update(state='running', multiplier='')  # a new boot resets both
                return Mock(returncode=255, stdout='', stderr='device offline')
            if command == STATE_QUERY:
                tuned = '30\nskip\nskip\ntrue' if monitor['multiplier'] else '\nverify\nverify\n'
                booted = '1' if monitor.get('booted') else ''
                return Mock(returncode=0, stdout=f"{monitor['state']}\n{booted}\n{tuned}\n", stderr='')
            if command == 'pidof system_server':
                return Mock(returncode=0, stdout=next(pids, '4242') + '\n', stderr='')
            if command == FRAMEWORK_QUERY:
                found = '\n'.join(f'Service {name}: found' for name in ('activity', 'package', 'settings'))
                return Mock(returncode=0, stdout=found + '\n', stderr='')
            if command == 'su -W -c ' + shlex.quote('; '.join(TUNE_COMMANDS + PAUSE_COMMANDS)):
                order.append('hold')
                monitor.update(state='stopped', multiplier='30')
                return Mock(returncode=0, stdout='', stderr='')
            if 'set-app-zygote-preload-timeout' in command:
                # One system_server (PID 4242) for the whole boot.
                if '!= 4242 ]' in command:
                    return Mock(returncode=1, stdout='', stderr='')
                order.append('preload')
                return Mock(returncode=0, stdout='4242\n', stderr='')
            if command == "su -W -c 'start hypsys_system'":
                order.append('release')
                monitor['state'] = 'running'
                return Mock(returncode=0, stdout='', stderr='')
            if command == 'id':
                output = 'uid=2000(shell)'
            elif command == "su -W -c 'id'":
                output = 'uid=0(root)'
            elif 'feature set selinux_hide' in command:
                output = 'uid=0(root)\nEnforcing\n'
            elif command == 'getprop sys.boot_completed':
                output = '1\n'
            elif command == 'pm path me.weishu.kernelsu':
                output = 'package:/system/app/KernelSU.apk\n'
            else:
                output = ''
            return Mock(returncode=0, stdout=output, stderr='')

        def kernel(_config):
            order.append('kernel')
            if failure:
                raise RuntimeError(failure)
            return {'migrated': True, 'reboot_required': True}

        def uninstall(_config):
            order.append('uninstall')
            return {'migrated': False, 'unsupported': True, 'reason': 'Unknown hook is preserved.'}

        def standard(_config, platform_context=None):
            order.append('native')
            if native_left[0]:
                native_left[0] -= 1
                monitor.update(state='running', multiplier='')  # the guest rebooted
                raise RuntimeError('Flutter overlay command failed: adb: device offline')
            if framework_left[0]:
                framework_left[0] -= 1
                monitor['booted'] = True  # sys.boot_completed survives a system_server restart
                raise RuntimeError('Flutter overlay command failed: cmd: Failure calling service settings: '
                                   'Broken pipe (32)')

        def lifecycle(_config):
            order.append('lifecycle')
            return {'migrated': False}
        with tempfile.TemporaryDirectory() as temporary, patch.object(launch, 'ROOT', Path(temporary)), patch.object(launch, 'is_os4', return_value=supported), patch.object(launch, 'adb', side_effect=adb) as transport, patch.object(os4_defaults, 'apply_sensor_defaults'), patch.object(boot, 'migrate_kernel_helper', side_effect=kernel), patch.object(boot, 'migrate_uninstall_hook', side_effect=uninstall), patch.object(boot, 'migrate_lifecycle_hooks', side_effect=lifecycle), patch.object(native, 'install', side_effect=standard), patch('core_context.load', return_value={}), patch('apply_app_compat.install_prebuilt', return_value={'installed': True}), patch('sys.stdout', new_callable=io.StringIO) as output:
            launch.initialize(config, software_emulation=software_emulation)
            record = json.loads((Path(temporary) / 'local/last-boot.json').read_text())
        return (order, output.getvalue(), transport.call_args_list, record)

    def test_os4_migrates_known_hooks_before_native_module_installation(self):
        order, output, calls, record = self.initialize()
        self.assertEqual(order, ['kernel', 'uninstall', 'lifecycle', 'native'])
        self.assertIn('current user settings are preserved', output)
        self.assertIn('Unknown hook is preserved', output)
        self.assertFalse(any(('reboot' in str(call) or 'ctl.restart' in str(call) for call in calls)))
        self.assertEqual(record['name'], 'Any_Renamed_AVD')

    def test_unknown_legacy_source_does_not_abort_native_initialization(self):
        order, output, _, _ = self.initialize(failure='Unknown owned helper checksum')
        self.assertEqual(order, ['kernel', 'uninstall', 'lifecycle', 'native'])
        self.assertIn('kernel helper is preserved: Unknown owned helper checksum', output)
        self.assertIn('HyperOS is ready', output)

    def test_slow_guest_poll_timeouts_keep_waiting_for_boot(self):
        with patch.object(launch.time, 'sleep'):
            order, output, _, _ = self.initialize(slow_polls=2)
        self.assertEqual(order, ['kernel', 'uninstall', 'lifecycle', 'native'])
        self.assertIn('HyperOS is ready', output)

    def test_software_emulation_pauses_boot_monitor_until_boot_completes(self):
        order, output, calls, _ = self.initialize(software_emulation=True)
        # Paused once before setup, restarted right after sys.boot_completed.
        self.assertEqual(order, ['hold', 'preload', 'release', 'kernel', 'uninstall', 'lifecycle', 'native'])
        self.assertIn('HyperOS BootMonitor paused', output)
        self.assertIn('restarted after boot', output)
        self.assertEqual(sum("stop hypsys_system" in str(call) for call in calls), 1)

    def test_software_emulation_extends_the_zygote_preload_wait_once_per_system_server(self):
        with patch.object(launch, 'GUARD_INTERVAL', 0), patch.object(launch.time, 'sleep'):
            order, output, calls, _ = self.initialize(software_emulation=True, slow_polls=3)
        # Set right after root, before the first slow poll, then kept per PID.
        self.assertEqual(order[:3], ['hold', 'preload', 'release'])
        self.assertEqual(order.count('preload'), 1)
        with patch.object(launch.time, 'sleep'):
            order, _, _, _ = self.initialize(software_emulation=True)
        self.assertEqual(order[:3], ['hold', 'preload', 'release'])
        self.assertIn('zygote preload wait extended to 450 s (system_server PID 4242)', output)
        command = next(call.args[2] for call in calls if 'zygote-preload' in str(call))
        self.assertNotIn('su ', command)  # ActivityManager accepts it from the shell user
        self.assertIn('set-app-zygote-preload-timeout 450000', command)
        # A new system_server gets the setting again; failures keep the last PID.
        replies = [Mock(returncode=0, stdout='5151\n', stderr=''), Mock(returncode=20, stdout='', stderr=''),
                   subprocess.TimeoutExpired(['adb'], 30)]
        with patch('sys.stdout', new_callable=io.StringIO), \
                patch.object(launch, 'adb', side_effect=replies) as transport:
            self.assertEqual(launch.extend_zygote_preload({'port': 5590}, '4242'), '5151')
            self.assertEqual(launch.extend_zygote_preload({'port': 5590}, '5151'), '5151')
            self.assertEqual(launch.extend_zygote_preload({'port': 5590}, '5151'), '5151')
        self.assertIn('"$pid" != 4242 ]', transport.call_args_list[0].args[2])
        self.assertIn('"$pid" != 5151 ]', transport.call_args_list[1].args[2])

    def test_software_emulation_resumes_setup_after_a_firmware_reboot(self):
        with patch.object(launch.time, 'sleep'):
            order, output, _, _ = self.initialize(software_emulation=True, setup_failures=1,
                                                  uptimes=(900.0, None, 300.0))
        self.assertEqual(order[:3], ['hold', 'setup-interrupted', 'hold'])
        self.assertEqual(order[-5:], ['release', 'kernel', 'uninstall', 'lifecycle', 'native'])
        self.assertIn('restarted during setup', output)
        self.assertIn('HyperOS is ready', output)

    def test_software_emulation_reboots_during_post_boot_setup_rerun_it_on_the_next_boot(self):
        setup = ['kernel', 'uninstall', 'lifecycle', 'native']
        with patch.object(launch.time, 'sleep'):
            order, output, _, _ = self.initialize(software_emulation=True, native_failures=1,
                                                  uptimes=(900.0, 7200.0, 40.0, 300.0, 600.0))
        # The next boot is guarded again before the whole setup repeats.
        self.assertEqual(order, ['hold', 'preload', 'release', *setup, 'hold', 'preload', 'release', *setup])
        self.assertIn('restarted during post-boot setup', output)
        self.assertIn('HyperOS is ready', output)
        # The guest was already restarting when boot handed over to setup.
        with patch.object(launch.time, 'sleep'):
            order, _, _, _ = self.initialize(software_emulation=True, native_failures=1,
                                             uptimes=(900.0, None, 300.0, 600.0))
        self.assertEqual(order, ['hold', 'preload', 'release', *setup, 'hold', 'preload', 'release', *setup])
        failures = (
            # The guest kept running: the failure is real.
            {'software_emulation': True, 'native_failures': 1, 'uptimes': (900.0, 7200.0, 7260.0)},
            # Hardware-accelerated launches never retry.
            {'native_failures': 1},
            # Restarts are bounded.
            {'software_emulation': True, 'native_failures': 3,
             'uptimes': (900.0, 7200.0, 40.0) * 3},
        )
        for options in failures:
            with self.subTest(options=options), patch.object(launch.time, 'sleep'), \
                    self.assertRaisesRegex(RuntimeError, 'device offline'):
                self.initialize(**options)

    def test_software_emulation_framework_restart_during_setup_waits_for_android_and_reruns(self):
        setup = ['kernel', 'uninstall', 'lifecycle', 'native']
        with patch.object(launch.time, 'sleep'):
            # The kernel keeps running; only system_server changed PID.
            order, output, calls, _ = self.initialize(
                software_emulation=True, framework_failures=1,
                uptimes=(900.0, 7200.0, 7300.0, 7400.0, 7500.0), frameworks=('4242', '5151', '5151'))
        # The new system_server gets the preload wait again; boot is already
        # complete, so BootMonitor is not paused a second time.
        self.assertEqual(order, ['hold', 'preload', 'release', *setup, 'preload', *setup])
        self.assertIn('continuing when Android is ready again', output)
        self.assertIn('HyperOS is ready', output)
        self.assertGreaterEqual(sum(FRAMEWORK_QUERY in str(call) for call in calls), 2)
        with patch.object(launch.time, 'sleep'), self.assertRaisesRegex(RuntimeError, 'Broken pipe'):
            # Same system_server and kernel: the failure is real.
            self.initialize(software_emulation=True, framework_failures=1,
                            uptimes=(900.0, 7200.0, 7300.0), frameworks=('4242', '4242'))

    def test_framework_wait_needs_every_setup_service_and_a_deadline(self):
        missing = Mock(returncode=0, stdout='Service activity: found\nService package: found\n'
                                            'Service settings: not found\n', stderr='')
        ready = Mock(returncode=0, stdout='Service activity: found\nService package: found\n'
                                          'Service settings: found\n', stderr='')
        with patch.object(launch, 'extend_zygote_preload', side_effect=lambda c, p, **_: '5151') as preload, \
                patch.object(launch, 'adb', side_effect=[missing, ready]) as transport, \
                patch.object(launch.time, 'sleep'):
            launch.wait_for_framework({'port': 5590}, launch.time.monotonic() + 60, 60)
        self.assertEqual(transport.call_count, 2)
        self.assertEqual(preload.call_args_list[1].args[1], '5151')
        with patch.object(launch, 'extend_zygote_preload', return_value=None), \
                patch.object(launch, 'adb', return_value=missing), patch.object(launch.time, 'sleep'), \
                self.assertRaisesRegex(RuntimeError, 'did not become ready'):
            launch.wait_for_framework({'port': 5590}, launch.time.monotonic() - 1, 60)

    def test_setup_failure_without_reboot_stays_fatal(self):
        with self.assertRaisesRegex(RuntimeError, 'validation failed'):
            self.initialize(software_emulation=True, setup_failures=1, uptimes=(900.0, 960.0))
        with self.assertRaisesRegex(RuntimeError, 'validation failed'):
            self.initialize(setup_failures=1)

    def test_paused_boot_monitor_is_restored_by_the_guest_without_the_launcher(self):
        restore = host_platform.boot_monitor_restore('hypsys_system', limit=600)
        self.assertTrue(restore.startswith('setsid sh -c '))
        self.assertTrue(restore.endswith(' </dev/null >/dev/null 2>&1 &'))
        loop = shlex.split(restore)[3]
        self.assertIn('[ "$(getprop sys.boot_completed)" != 1 ]', loop)
        self.assertIn('[ $i -lt 60 ]', loop)  # bounded: 600 s of 10 s polls
        self.assertTrue(loop.endswith('start hypsys_system'))
        # The guest waits at least as long as the launcher's own boot wait.
        with patch.dict(os.environ, {'HYPEROS_AVD_BOOT_TIMEOUT': '21605'}):
            self.assertIn('[ $i -lt 2161 ]', host_platform.boot_monitor_restore())
        with patch.dict(os.environ, {}, clear=True):
            self.assertIn(f'[ $i -lt {host_platform.TCG_BOOT_TIMEOUT // 10} ]', host_platform.boot_monitor_restore())
        # The pause and its restore are one root command, so a cancelled or
        # timed-out launch cannot leave the service stopped.
        replies = iter([Mock(returncode=0, stdout='running\n\n30\nskip\nskip\ntrue\n', stderr=''),
                        Mock(returncode=0, stdout='', stderr='')])
        with patch('sys.stdout', new_callable=io.StringIO), \
                patch.object(launch, 'adb', side_effect=lambda *a, **k: next(replies)) as transport:
            self.assertTrue(launch.guard_slow_boot({'port': 5590}))
        root = shlex.split(transport.call_args_list[1].args[2])[3]
        self.assertEqual(root, 'stop hypsys_system; ' + host_platform.boot_monitor_restore())

    def test_hardware_acceleration_leaves_boot_monitor_untouched(self):
        order, _, calls, _ = self.initialize()
        self.assertNotIn('hold', order)
        self.assertFalse(any('hypsys_system' in str(call) or 'zygote-preload' in str(call) for call in calls))

    def test_boot_monitor_is_paused_only_while_it_can_still_reboot(self):
        config = {'port': 5590}
        tuned, untuned = '30\nskip\nskip\ntrue\n', '\nverify\nverify\n\n'
        for state, held, root_calls in (('running\n\n' + untuned, True, 1), ('stopped\n\n' + tuned, False, 0),
                                        ('running\n1\n' + untuned, False, 0), ('\n\n' + tuned, False, 0),
                                        ('stopped\n\n' + untuned, False, 1), ('running\n\n' + tuned, True, 1)):
            replies = iter([Mock(returncode=0, stdout=state, stderr=''), Mock(returncode=0, stdout='', stderr='')])
            with self.subTest(state=state), patch('sys.stdout', new_callable=io.StringIO), \
                    patch.object(launch, 'adb', side_effect=lambda *a, **k: next(replies)) as transport:
                self.assertEqual(launch.guard_slow_boot(config), held)
            # Only a running boot that still needs a change gets one root command.
            self.assertEqual(transport.call_count, 1 + root_calls)
        replies = iter([Mock(returncode=0, stdout='running\n\n' + untuned, stderr=''),
                        Mock(returncode=1, stdout='', stderr='su: not found')])
        with patch.object(launch, 'adb', side_effect=lambda *a, **k: next(replies)):
            self.assertFalse(launch.guard_slow_boot(config))
        with patch.object(launch, 'adb', side_effect=subprocess.TimeoutExpired(['adb'], 15)):
            self.assertFalse(launch.guard_slow_boot(config))

    def test_other_os_does_not_invoke_os4_migrations(self):
        order, _, _, _ = self.initialize(supported=False)
        self.assertEqual(order, [])

if __name__ == '__main__':
    unittest.main()


# --- tests/test_launch_optional_patches.py ---

'Keep unknown optional workloads local without masking integrity failures.'

class OptionalPatchTests(unittest.TestCase):

    def test_only_explicit_untouched_outcome_is_skipped(self):
        outcomes = {}
        with patch('sys.stdout', new_callable=io.StringIO):
            launch.optional_patch(outcomes, 'weather', Mock(side_effect=UnsupportedPatch('Unknown APK')))
        self.assertEqual(outcomes, {'weather': {'state': 'unsupported', 'reason': 'Unknown APK'}})
        for failure in (RuntimeError('Unknown owned payload'), OSError('read failure'), subprocess.CalledProcessError(1, 'adb')):
            with self.subTest(error=failure), self.assertRaises(type(failure)):
                launch.optional_patch({}, 'weather', Mock(side_effect=failure))

    def _initialize(self, source, failure=None, mandatory_failure=None):
        order = []

        def transport(_config, *args, **_kwargs):
            command = args[-1]
            output = 'uid=2000(shell)' if command == 'id' else 'uid=0(root)' if command == "su -W -c 'id'" else 'uid=0(root)\nEnforcing' if 'feature set selinux_hide' in command else '1' if command == 'getprop sys.boot_completed' else 'package:/system/app/KernelSU.apk' if command == 'pm path me.weishu.kernelsu' else ''
            return Mock(returncode=0, stdout=output, stderr='')

        def record(name, error=None):

            def call(*_args, **_kwargs):
                order.append(name)
                if error:
                    raise error
                return {'installed': True, 'features': ['weather', 'oem-camera', 'parrot-camera']}
            return call
        imports = {'os4_defaults.apply_sensor_defaults': Mock(), 'os4_defaults.apply_runtime': record('defaults'), 'os4_pad.apply_runtime': record('defaults'), 'os4_pad.align_window': record('window'), 'apply_native_compat.install': record('native', mandatory_failure), 'core_context.load': Mock(return_value={'schema': 1, 'identity_sources': []}), 'apply_app_compat.install_prebuilt': record('apps', failure), 'apply_flutter_fix.install': Mock(side_effect=AssertionError('Legacy Flutter installer invoked')), 'apply_navigation_fix.install': Mock(side_effect=AssertionError('Legacy navigation installer invoked')), 'apply_weather_fix.install': Mock(side_effect=AssertionError('Legacy Weather installer invoked')), 'apply_assistant_fix.install': Mock(side_effect=AssertionError('Legacy XiaoAI installer invoked')), 'apply_xiaomi_camera_fix.install': Mock(side_effect=AssertionError('Legacy Phone camera invoked')), 'apply_pad_camera_fix.install': Mock(side_effect=AssertionError('Legacy Pad ANGLE invoked')), 'apply_pad_camera_native_fix.install': Mock(side_effect=AssertionError('Legacy Pad camera invoked'))}
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
            root = Path(temporary)
            (root / 'local').mkdir()
            (root / 'local/build.json').write_text(json.dumps({'source': source}))
            stack.enter_context(patch.object(launch, 'ROOT', root))
            stack.enter_context(patch.object(launch, 'adb', side_effect=transport))
            stack.enter_context(patch.object(launch, 'migrate_boot_service_helpers', side_effect=record('migration')))
            stack.enter_context(patch('sys.stdout', new_callable=io.StringIO))
            for target, effect in imports.items():
                stack.enter_context(patch(target, side_effect=effect))
            launch.initialize({'name': 'Renamed_Device', 'port': 5586, 'camera_bridge': True})
            result = json.loads((root / 'local/last-boot.json').read_text())
        return (order, result)

    def test_phone_uses_two_common_owners_without_per_app_installers(self):
        order, result = self._initialize('official-hongkong-ota')
        self.assertEqual(order, ['defaults', 'migration', 'native', 'apps'])
        self.assertEqual(set(result['patch_outcomes']), {'core', 'apps'})

    def test_pad_uses_the_same_common_owners_as_phone(self):
        order, result = self._initialize('official-yingtian-ota')
        self.assertEqual(order, ['defaults', 'window', 'migration', 'native', 'apps'])
        self.assertEqual(set(result['patch_outcomes']), {'core', 'apps'})

    def test_mandatory_shared_engine_failure_stays_fatal(self):
        with self.assertRaisesRegex(RuntimeError, 'Unknown shared engine'):
            self._initialize('official-hongkong-ota', mandatory_failure=RuntimeError('Unknown shared engine'))

    def test_optional_integrity_failure_stays_fatal(self):
        with self.assertRaisesRegex(RuntimeError, 'Unrelated module'):
            self._initialize('official-yingtian-ota', failure=RuntimeError('Unrelated module'))

if __name__ == '__main__':
    unittest.main()


# --- tests/test_launch_userdata.py ---

'Guard launch-time userdata creation and offline filesystem preparation.'

class LaunchUserdataTests(unittest.TestCase):

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.name = 'Renamed_User_AVD'
        self.avd = self.root / 'avd' / (self.name + '.avd')
        self.avd.mkdir(parents=True)
        self.template = self.root / 'images/userdata.img'
        self.template.parent.mkdir()
        self.template.write_bytes(b'clean userdata template')
        self.config = {'name': self.name, 'sdk': '/unused/sdk', 'hardware': {}}
        self.sdk = Path(self.config['sdk'])
        self.patch_root = patch.object(launch, 'ROOT', self.root)
        self.patch_root.start()
        self.addCleanup(self.patch_root.stop)
        self.write_capacity('32G')

    def write_capacity(self, value):
        lines = ['hw.ramSize=6144', 'hw.cpu.ncore=4']
        if value is not None:
            lines.append('disk.dataPartition.size=' + value)
        (self.avd / 'config.ini').write_text('\n'.join(lines) + '\n')

    def existing(self):
        userdata = self.avd / 'userdata-qemu.img'
        userdata.write_bytes(b'retained userdata')
        return userdata

    def test_legacy_empty_hardware_uses_configured_capacity(self):
        userdata = self.existing()
        with patch('manage.validate_userdata') as validate, patch('manage.resize', return_value='repaired') as resize, patch('userdata_resize.check_dependencies') as dependencies, patch.object(launch.shutil, 'copyfile') as copy:
            result = launch.prepare_userdata(self.config)
        self.assertEqual(result, 'repaired')
        validate.assert_called_once_with(self.sdk, self.avd)
        resize.assert_called_once_with(self.sdk, self.avd, 32, allow_guest=True)
        dependencies.assert_not_called()
        copy.assert_not_called()
        self.assertEqual(userdata.read_bytes(), b'retained userdata')

    def test_missing_hardware_and_partial_hardware_use_configured_capacity(self):
        self.existing()
        for hardware in (None, {'hw.ramSize': '8192'}):
            with self.subTest(hardware=hardware):
                config = dict(self.config)
                if hardware is None:
                    config.pop('hardware')
                else:
                    config['hardware'] = hardware
                with patch('manage.validate_userdata'), patch('manage.resize') as resize:
                    launch.prepare_userdata(config)
                resize.assert_called_once_with(self.sdk, self.avd, 32, allow_guest=True)

    def test_runtime_capacity_overrides_configured_capacity(self):
        self.existing()
        self.config['hardware']['disk.dataPartition.size'] = '48G'
        with patch('manage.validate_userdata'), patch('manage.resize') as resize:
            launch.prepare_userdata(self.config)
        resize.assert_called_once_with(self.sdk, self.avd, 48, allow_guest=True)

    def test_valid_configured_sizes_reach_resize_as_gib(self):
        self.existing()
        for gib in (6, 32, 64, 1024):
            with self.subTest(gib=gib):
                self.write_capacity(f'{gib}G')
                with patch('manage.validate_userdata'), patch('manage.resize') as resize:
                    launch.prepare_userdata(self.config)
                resize.assert_called_once_with(self.sdk, self.avd, gib, allow_guest=True)

    def test_missing_or_invalid_capacity_refuses_before_mutation(self):
        for capacity in (None, '', '32', '32M', '-1G', '1.5G', 'G', '0G', '5G', '1025G'):
            with self.subTest(capacity=capacity):
                self.write_capacity(capacity)
                with patch('manage.validate_userdata') as validate, patch('manage.resize') as resize, patch('userdata_resize.check_dependencies') as dependencies, patch.object(launch.shutil, 'copyfile') as copy:
                    with self.assertRaisesRegex(RuntimeError, 'capacity'):
                        launch.prepare_userdata(self.config)
                dependencies.assert_not_called()
                copy.assert_not_called()
                validate.assert_not_called()
                resize.assert_not_called()

    def test_invalid_runtime_capacity_is_not_replaced_by_config_fallback(self):
        for capacity in (None, 32, False, '32M'):
            with self.subTest(capacity=capacity):
                self.config['hardware']['disk.dataPartition.size'] = capacity
                with patch('manage.validate_userdata') as validate, patch('manage.resize') as resize, patch.object(launch.shutil, 'copyfile') as copy:
                    with self.assertRaisesRegex(RuntimeError, 'capacity'):
                        launch.prepare_userdata(self.config)
                copy.assert_not_called()
                validate.assert_not_called()
                resize.assert_not_called()

    def test_missing_fresh_dependencies_refuse_before_template_copy(self):
        with patch('userdata_resize.check_dependencies', side_effect=RuntimeError('Missing e2fsprogs')) as dependencies, patch.object(launch.shutil, 'copyfile') as copy, patch('manage.validate_userdata') as validate, patch('manage.resize') as resize:
            with self.assertRaisesRegex(RuntimeError, 'e2fsprogs'):
                launch.prepare_userdata(self.config)
        dependencies.assert_called_once_with(self.sdk)
        copy.assert_not_called()
        validate.assert_not_called()
        resize.assert_not_called()
        self.assertFalse((self.avd / 'userdata-qemu.img').exists())

    def test_fresh_creation_checks_dependencies_then_validates_before_resize(self):
        order = Mock()
        with patch('userdata_resize.check_dependencies') as dependencies, patch.object(launch.shutil, 'copyfile', wraps=launch.shutil.copyfile) as copy, patch('manage.validate_userdata') as validate, patch('manage.resize', return_value='expanded') as resize:
            for name, function in (('dependencies', dependencies), ('copy', copy), ('validate', validate), ('resize', resize)):
                order.attach_mock(function, name)
            result = launch.prepare_userdata(self.config)
        self.assertEqual(result, 'expanded')
        self.assertEqual([item[0] for item in order.mock_calls], ['dependencies', 'copy', 'validate', 'resize'])
        dependencies.assert_called_once_with(self.sdk)
        copy.assert_called_once_with(self.template, self.avd / 'userdata-qemu.img')
        validate.assert_called_once_with(self.sdk, self.avd)
        resize.assert_called_once_with(self.sdk, self.avd, 32, allow_guest=True)
        self.assertEqual((self.avd / 'userdata-qemu.img').read_bytes(), self.template.read_bytes())

    def test_existing_validation_failure_prevents_resize_and_copy(self):
        userdata = self.existing()
        with patch('manage.validate_userdata', side_effect=RuntimeError('Invalid QCOW2 chain')) as validate, patch('manage.resize') as resize, patch.object(launch.shutil, 'copyfile') as copy:
            with self.assertRaisesRegex(RuntimeError, 'QCOW2'):
                launch.prepare_userdata(self.config)
        validate.assert_called_once_with(self.sdk, self.avd)
        resize.assert_not_called()
        copy.assert_not_called()
        self.assertEqual(userdata.read_bytes(), b'retained userdata')

    def test_opaque_existing_data_is_backed_up_before_owned_guest_repair(self):
        userdata = self.existing()
        self.config['port'] = 5588
        folder = self.root / 'backups' / 'saved'
        deferred = {'guest_required': True, 'userdata_capacity_token': {'nonce': 'private'}}
        order = Mock()
        with patch('manage.validate_userdata'), patch('manage.resize', return_value=deferred), patch('manage.backup', return_value=folder) as backup, patch('manage.prepare_storage', return_value={'capacity_proof': 'verified-in-guest'}) as repair:
            order.attach_mock(backup, 'backup')
            order.attach_mock(repair, 'repair')
            result = launch.prepare_userdata(self.config)
        self.assertEqual([call[0] for call in order.mock_calls], ['backup', 'repair'])
        backup.assert_called_once_with(self.root, self.name)
        repair.assert_called_once_with(self.root, self.name, 5588, self.sdk, 32, folder)
        self.assertEqual(result, {'capacity_proof': 'verified-in-guest'})
        self.assertEqual(userdata.read_bytes(), b'retained userdata')

    def test_guest_repair_backup_failure_stops_before_starting_guest(self):
        userdata = self.existing()
        self.config['port'] = 5588
        with patch('manage.validate_userdata'), patch('manage.resize', return_value={'guest_required': True}), patch('manage.backup', side_effect=OSError('backup failed')), patch('manage.prepare_storage') as repair:
            with self.assertRaisesRegex(OSError, 'backup failed'):
                launch.prepare_userdata(self.config)
        repair.assert_not_called()
        self.assertEqual(userdata.read_bytes(), b'retained userdata')

    def test_encrypted_disk_growth_creates_backup_before_managed_resize_and_guest(self):
        userdata = self.existing()
        self.config['port'] = 5596
        folder = self.root / 'backups' / 'before-encrypted-growth'
        order = Mock()
        with patch('manage.validate_userdata') as validate, patch('manage.resize', side_effect=OfflineBackupRequiredError('matching complete offline backup')) as resize, patch('manage.backup', return_value=folder) as backup, patch('manage.prepare_storage', return_value={'prepared_filesystem_bytes': 32 * 1024 ** 3}) as repair:
            for name, function in (('validate', validate), ('resize', resize), ('backup', backup), ('repair', repair)):
                order.attach_mock(function, name)
            result = launch.prepare_userdata(self.config)
        self.assertEqual([call[0] for call in order.mock_calls], ['validate', 'resize', 'backup', 'repair'])
        backup.assert_called_once_with(self.root, self.name)
        repair.assert_called_once_with(self.root, self.name, 5596, self.sdk, 32, folder)
        self.assertEqual(result['prepared_filesystem_bytes'], 32 * 1024 ** 3)
        self.assertEqual(userdata.read_bytes(), b'retained userdata')

    def test_encrypted_disk_growth_backup_failure_preserves_data_without_boot(self):
        userdata = self.existing()
        with patch('manage.validate_userdata'), patch('manage.resize', side_effect=OfflineBackupRequiredError('offline backup')), patch('manage.backup', side_effect=OSError('encrypted backup failed')), patch('manage.prepare_storage') as repair, patch.object(launch.shutil, 'copyfile') as copy:
            with self.assertRaisesRegex(OSError, 'encrypted backup failed'):
                launch.prepare_userdata(self.config)
        repair.assert_not_called()
        copy.assert_not_called()
        self.assertEqual(userdata.read_bytes(), b'retained userdata')

    def test_other_opaque_refusals_cannot_create_backup_or_boot(self):
        userdata = self.existing()
        with patch('manage.validate_userdata'), patch('manage.resize', side_effect=OpaqueFilesystemError('mismatched or unknown chain')), patch('manage.backup') as backup, patch('manage.prepare_storage') as repair:
            with self.assertRaisesRegex(OpaqueFilesystemError, 'mismatched'):
                launch.prepare_userdata(self.config)
        backup.assert_not_called()
        repair.assert_not_called()
        self.assertEqual(userdata.read_bytes(), b'retained userdata')

    def test_interrupted_activation_recovers_original_before_fresh_copy(self):
        from userdata_resize import PENDING
        original = self.avd / PENDING / 'original'
        original.mkdir(parents=True)
        retained = original / 'userdata-qemu.img'
        retained.write_bytes(b'original interrupted userdata')
        overlay = original / 'userdata-qemu.img.qcow2'
        overlay.write_bytes(b'original interrupted overlay')
        order = Mock()

        def recover(*_, **kwargs):
            retained.replace(self.avd / retained.name)
            overlay.replace(self.avd / overlay.name)
            return 'recovered and expanded'
        with patch('manage.resize', side_effect=recover) as resize, patch('manage.validate_userdata') as validate, patch('userdata_resize.check_dependencies') as dependencies, patch.object(launch.shutil, 'copyfile') as copy:
            order.attach_mock(resize, 'resize')
            order.attach_mock(validate, 'validate')
            result = launch.prepare_userdata(self.config)
        self.assertEqual(result, 'recovered and expanded')
        resize.assert_called_once_with(self.sdk, self.avd, 32, allow_guest=True)
        validate.assert_called_once_with(self.sdk, self.avd)
        self.assertEqual([item[0] for item in order.mock_calls], ['resize', 'validate'])
        copy.assert_not_called()
        dependencies.assert_not_called()
        self.assertEqual((self.avd / retained.name).read_bytes(), b'original interrupted userdata')
        self.assertEqual((self.avd / overlay.name).read_bytes(), b'original interrupted overlay')

    def test_bad_pending_transaction_refuses_before_fresh_copy(self):
        from userdata_resize import PENDING
        for kind in ('directory', 'broken_symlink'):
            with self.subTest(kind=kind):
                pending = self.avd / PENDING
                if kind == 'directory':
                    pending.mkdir()
                else:
                    pending.symlink_to(self.avd / 'missing-transaction')
                try:
                    with patch('manage.resize', side_effect=RuntimeError('Unknown pending transaction')) as resize, patch('manage.validate_userdata') as validate, patch('userdata_resize.check_dependencies') as dependencies, patch.object(launch.shutil, 'copyfile') as copy:
                        with self.assertRaisesRegex(RuntimeError, 'pending transaction'):
                            launch.prepare_userdata(self.config)
                    resize.assert_called_once_with(self.sdk, self.avd, 32, allow_guest=True)
                    copy.assert_not_called()
                    dependencies.assert_not_called()
                    validate.assert_not_called()
                    self.assertFalse((self.avd / 'userdata-qemu.img').exists())
                finally:
                    pending.rmdir() if kind == 'directory' else pending.unlink()

if __name__ == '__main__':
    unittest.main()
