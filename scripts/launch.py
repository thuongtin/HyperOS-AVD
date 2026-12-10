#!/usr/bin/env python3
"""Cold-boot only the project AVD and initialize KernelSU on fresh userdata."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import time

from common import ROOT, adb, fetch_ksu, host_check, port_free, runtime
import host_platform
from setup import configure

VULKAN_BASE_FEATURES = 'VulkanBatchedDescriptorSetUpdate'
# Seconds between software-emulation boot guard checks while waiting for boot.
GUARD_INTERVAL = 60
# Guest restarts tolerated during software-emulation post-boot setup.
SETUP_RESTARTS = 2
# Framework services the post-boot setup calls through adb shell.
FRAMEWORK_SERVICES = ('activity', 'package', 'settings')


def is_os4():
    build = ROOT / 'local/build.json'
    return build.is_file() and json.loads(build.read_text()).get('source') in (
        'official-hongkong-ota', 'official-yingtian-ota')


def vulkan_features(build):
    """Select audited descriptor, submission and presentation workarounds."""
    from patch_pad_hwui import BEFORE, AFTER, PHONE_BEFORE, PHONE_AFTER, PHONE_PROFILE
    renderer, receipt = build.get('hwui_renderer'), build.get('hwui')
    phone = {'before': PHONE_BEFORE, 'after': PHONE_AFTER, 'profile': PHONE_PROFILE}
    pad = {'before': BEFORE, 'after': AFTER}
    # Delivered Pad receipts predate the renderer field and describe the exact
    # baked Vulkan recipe. No other receipt may infer a missing renderer.
    verified_pad = receipt == pad and (renderer == 'skiavk' or 'hwui_renderer' not in build)
    if not (verified_pad or receipt == phone and renderer == 'skiavk'):
        return []
    from rear_display_config import runtime_options
    features = VULKAN_BASE_FEATURES
    if runtime_options(build):
        # Keep presentation behavior and avoid the observed gfxstream
        # queue-sequence stall in the verified physical dual-display workload.
        features += ',-GLAsyncSwap,-VulkanQueueSubmitWithCommands'
    return ['-feature', features]


def prepare_userdata(config):
    """Repair disk/filesystem mismatches before the owned Emulator can open them."""
    avd = ROOT / 'avd' / (config['name'] + '.avd')
    properties = dict(line.split('=', 1) for line in (avd / 'config.ini').read_text().splitlines()
                      if '=' in line)
    storage = config.get('hardware', {}).get('disk.dataPartition.size',
                                             properties.get('disk.dataPartition.size'))
    if (not isinstance(storage, str) or not storage.endswith('G') or not storage[:-1].isdigit()
            or not 6 <= int(storage[:-1]) <= 1024):
        raise RuntimeError('Missing or invalid userdata capacity in this AVD configuration.')
    from manage import resize, validate_userdata
    from userdata_resize import OfflineBackupRequiredError, PENDING
    def offline_resize():
        try:
            return resize(Path(config['sdk']), avd, int(storage[:-1]), allow_guest=True)
        except OfflineBackupRequiredError:
            # Only a validated encrypted-growth source can request a backup;
            # unknown layouts and mismatched chains keep their refusal.
            return {'guest_required': True}
    pending = avd / PENDING
    recovered = None
    if pending.exists() or pending.is_symlink():
        # An interrupted activation can temporarily have no active base. Its
        # original chain must be recovered before considering a fresh template.
        recovered = offline_resize()
    userdata = avd / 'userdata-qemu.img'
    if not userdata.exists():
        from userdata_resize import check_dependencies
        check_dependencies(Path(config['sdk']))
        print('Creating fresh userdata from the clean release template.', flush=True)
        shutil.copyfile(ROOT / 'images/userdata.img', userdata)
    validate_userdata(Path(config['sdk']), avd)
    result = recovered if recovered is not None else offline_resize()
    if isinstance(result, dict) and result.get('guest_required'):
        from manage import backup, prepare_storage
        folder = backup(ROOT, config['name'])
        result = prepare_storage(ROOT, config['name'], config['port'],
                                 Path(config['sdk']), int(storage[:-1]), folder)
    return result


def skip_oobe(config):
    command = '\n'.join([
        'set -e',
        'settings put global device_provisioned 1',
        'settings put secure user_setup_complete 1',
        'pm disable-user --user 0 com.android.provision',
        'am force-stop com.android.provision',
        'input keyevent 224',
        'wm dismiss-keyguard',
        'am start -W -a android.intent.action.MAIN -c android.intent.category.HOME '
        '-n com.miui.home/com.miui.home.launcher.Launcher',
    ])
    adb(config, 'shell', 'su -W -c ' + shlex.quote(command), check=True, timeout=30)
    state = adb(config, 'shell',
                'settings get global device_provisioned\n'
                'settings get secure user_setup_complete\n'
                'pm list packages -d com.android.provision',
                capture_output=True, text=True, check=True, timeout=15).stdout.splitlines()
    if state != ['1', '1', 'package:com.android.provision']:
        raise RuntimeError('OOBE bypass validation failed: ' + repr(state))
    print('OOBE skipped. Existing userdata was preserved.', flush=True)


def migrate_boot_service_helpers(config):
    """Refresh only authenticated legacy hooks; keep optional failures local."""
    from apply_boot_service_fix import migrate_kernel_helper, migrate_uninstall_hook, migrate_lifecycle_hooks
    results = {}
    for name, migrate in (('kernel helper', migrate_kernel_helper),
                          ('uninstall hook', migrate_uninstall_hook),
                          ('lifecycle hooks', migrate_lifecycle_hooks)):
        try:
            outcome = migrate(config)
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            reason = str(error).splitlines()[0][:240] if str(error) else type(error).__name__
            print(f'Legacy boot-service {name} is preserved: {reason}', flush=True)
            results[name] = {'migrated': False, 'preserved': True, 'error': reason}
            continue
        results[name] = outcome
        if outcome.get('migrated'):
            print(f'Legacy boot-service {name} migrated; current user settings are preserved.', flush=True)
        elif outcome.get('unsupported'):
            print(outcome['reason'], flush=True)
        elif outcome.get('pending') or outcome.get('preserved'):
            print(f'Legacy boot-service {name} lifecycle choice is preserved.', flush=True)
    return results


def optional_patch(outcomes, feature, install, *arguments, **options):
    """Skip only an explicitly unsupported, untouched optional workload."""
    from patch_outcome import UnsupportedPatch
    try:
        result = install(*arguments, **options)
    except UnsupportedPatch as error:
        reason = str(error).splitlines()[0][:240]
        outcomes[feature] = {'state': 'unsupported', 'reason': reason}
        print(f'{feature}: original workload preserved; {reason}', flush=True)
        return None
    outcomes[feature] = {'state': 'checked'}
    return result


def guard_slow_boot(config, deadline=None):
    """Under software emulation only: let a slow boot finish instead of restarting.

    With root available and boot still running, pause HyperOS BootMonitor and
    set the runtime-only TCG boot properties (watchdog/ANR timeout scale, no
    boot-time dexopt). Nothing is persisted. Returns True when this call paused
    the service.
    """
    service = host_platform.TCG_BOOT_MONITOR_SERVICE
    properties = host_platform.TCG_BOOT_PROPERTIES
    try:
        query = '; '.join([f'getprop init.svc.{service}', 'getprop sys.boot_completed',
                           *(f'getprop {name}' for name, _ in properties)])
        state = adb(config, 'shell', query, capture_output=True, text=True, timeout=15, deadline=deadline)
        lines = state.stdout.splitlines() if state.returncode == 0 else []
        if len(lines) < 2 + len(properties) or lines[1].strip() == '1':
            return False
        pause = lines[0].strip() == 'running'
        commands = [f'/data/adb/ksu/bin/resetprop -n {name} {value}'
                    for (name, value), current in zip(properties, lines[2:]) if current.strip() != value]
        # The guest restores the service itself after boot, even without this launcher.
        commands += [f'stop {service}', host_platform.boot_monitor_restore(service)] if pause else []
        if not commands:
            return False
        result = adb(config, 'shell', 'su -W -c ' + shlex.quote('; '.join(commands)),
                     capture_output=True, text=True, timeout=30, deadline=deadline)
    except subprocess.TimeoutExpired:
        return False
    if result.returncode:
        return False
    print('Software emulation: relaxed boot watchdogs until boot completes'
          + (' (HyperOS BootMonitor paused).' if pause else '.'), flush=True)
    return pause


def extend_zygote_preload(config, configured=None, deadline=None):
    """Under software emulation only: lengthen the zygote preload wait.

    The setting lives in one system_server process, so it is applied again
    whenever a new system_server appears. Returns the PID that has it.
    """
    known = configured if configured and configured.isdigit() else '0'
    timeout = host_platform.TCG_ZYGOTE_PRELOAD_TIMEOUT_MS
    command = (f'pid=$(pidof system_server) && [ "$pid" != {known} ] && '
               f'cmd activity set-app-zygote-preload-timeout {timeout} >/dev/null && echo "$pid"')
    try:
        result = adb(config, 'shell', command, capture_output=True, text=True, timeout=30, deadline=deadline)
    except subprocess.TimeoutExpired:
        return configured
    pid = result.stdout.strip() if result.returncode == 0 else ''
    if not pid.isdigit():
        # Unchanged process, or ActivityManager is not published yet.
        return configured
    print(f'Software emulation: zygote preload wait extended to {timeout // 1000} s '
          f'(system_server PID {pid}).', flush=True)
    return pid


def release_boot_monitor(config):
    """Restart the paused service right after sys.boot_completed.

    The guest-side restore scheduled by guard_slow_boot does the same on its
    own; starting a running service is a no-op.
    """
    service = host_platform.TCG_BOOT_MONITOR_SERVICE
    adb(config, 'shell', 'su -W -c ' + shlex.quote(f'start {service}'), check=True, timeout=30)
    print('Software emulation: HyperOS BootMonitor restarted after boot.', flush=True)


def wait_for_adb(config, deadline, wait):
    while time.monotonic() < deadline:
        try:
            result = adb(config, 'shell', 'id', capture_output=True,
                         text=True, timeout=10, deadline=deadline)
            if result.returncode == 0 and 'uid=' in result.stdout:
                return
        except subprocess.TimeoutExpired:
            pass
        time.sleep(3)
    raise RuntimeError(f'ADB did not become ready within {wait // 60} minutes. '
                       'Inspect logs/emulator-current.log.')


def guest_uptime(config):
    """Seconds since the guest kernel started, or None while it is unreachable."""
    try:
        result = adb(config, 'shell', 'cat /proc/uptime', capture_output=True, text=True, timeout=15)
        return float(result.stdout.split()[0]) if result.returncode == 0 else None
    except (subprocess.TimeoutExpired, ValueError, IndexError):
        return None


def prepare_root(config, software_emulation=False):
    held = False
    if software_emulation:
        # Root from an earlier boot is enough; pause it before any slower setup step.
        held = guard_slow_boot(config)
    if is_os4():
        from os4_defaults import apply_sensor_defaults
        apply_sensor_defaults(config)
    from apply_kernelsu_update import bootstrap as ksu_bootstrap
    if is_os4():
        binary, manager_apk = ksu_bootstrap(ROOT)
    else:
        binary = ROOT / 'tools/ksud-aarch64-linux-android'
        manager_apk = ROOT / 'tools/KernelSU_v3.3.0_32601-release.apk'
    root = adb(config, 'shell', "su -W -c 'id'", capture_output=True, text=True, timeout=15)
    if 'uid=0(' not in root.stdout:
        from apply_kernelsu_update import initialize_fresh
        initialize_fresh(config, binary)
    result = adb(config, 'shell', "su -W -c 'id; getenforce; /data/adb/ksud feature set selinux_hide 0; /data/adb/ksud feature save'",
                 capture_output=True, text=True, timeout=20)
    if 'uid=0(' not in result.stdout or 'Enforcing' not in result.stdout or result.returncode:
        raise RuntimeError('KernelSU root/enforcing validation failed: ' + result.stdout + result.stderr)
    if software_emulation and not held:
        held = guard_slow_boot(config)
    return manager_apk, result, held


def framework_pid(config):
    """PID of the running system_server, or None while it is absent or unreachable."""
    try:
        result = adb(config, 'shell', 'pidof system_server', capture_output=True, text=True, timeout=15)
    except subprocess.TimeoutExpired:
        return None
    pid = result.stdout.strip() if result.returncode == 0 else ''
    return pid if pid.isdigit() else None


def restarted_since(config, started, framework=None):
    """True when the guest kernel restarted after ``started`` uptime seconds,
    or, when ``framework`` is given, system_server is no longer that PID.

    An unreachable guest counts as restarting; the next boot wait still has
    its own deadline if it never returns.
    """
    now = guest_uptime(config)
    if started is not None and (now is None or now < started):
        return True
    return framework is not None and framework_pid(config) != framework


def initialize(config, bypass_oobe=False, rotate_window=True, wait=300, software_emulation=False):
    restarts = SETUP_RESTARTS if software_emulation else 0
    while True:
        manager_apk, result = boot(config, wait, software_emulation)
        started = guest_uptime(config) if software_emulation else None
        framework = framework_pid(config) if software_emulation else None
        try:
            return setup(config, manager_apk, result, bypass_oobe, rotate_window)
        except (RuntimeError, OSError, subprocess.SubprocessError):
            # Post-boot setup can run for hours under software emulation. A
            # guest or framework restart in that window must not end the
            # launch or leave the next boot unguarded; every setup step is
            # safe to repeat. A fully loaded guest can trip the fixed 10-minute
            # PackageManager watchdog, which restarts only system_server.
            # An unreadable uptime right after boot already means the guest
            # was going away, so it cannot prove the failure was local.
            if not restarts or not (started is None or restarted_since(config, started, framework)):
                raise
            restarts -= 1
            print('The guest restarted during post-boot setup; continuing when Android is ready again.',
                  flush=True)


def wait_for_framework(config, deadline, wait, preloading=None):
    """Software emulation: wait until system_server publishes the services setup uses.

    sys.boot_completed stays 1 when only system_server restarts, so it cannot
    tell that the framework is back. The new process also needs the longer
    zygote preload wait before its WebView zygote starts.
    """
    query = '; '.join(f'service check {name}' for name in FRAMEWORK_SERVICES)
    while time.monotonic() < deadline:
        preloading = extend_zygote_preload(config, preloading, deadline=deadline)
        try:
            state = adb(config, 'shell', query, capture_output=True, text=True, timeout=30, deadline=deadline)
            if state.returncode == 0 and state.stdout.count(': found') == len(FRAMEWORK_SERVICES):
                return
        except subprocess.TimeoutExpired:
            pass
        time.sleep(10)
    raise RuntimeError(f'Android services did not become ready within {wait // 60} minutes. '
                       'Inspect logs/emulator-current.log.')


def boot(config, wait, software_emulation):
    """Wait for KernelSU root and sys.boot_completed; return (manager APK, root check)."""
    deadline = time.monotonic() + wait
    while True:
        wait_for_adb(config, deadline, wait)
        started = guest_uptime(config) if software_emulation else None
        try:
            manager_apk, result, held = prepare_root(config, software_emulation)
            break
        except (RuntimeError, subprocess.SubprocessError):
            # A software-emulated first boot can still be restarted by the
            # firmware before setup finishes. Retry on the next boot only when
            # the guest really restarted; any other failure stays fatal.
            if (not software_emulation or time.monotonic() >= deadline
                    or not restarted_since(config, started)):
                raise
            print('The guest restarted during setup; continuing on the next boot.', flush=True)
    deadline = time.monotonic() + wait
    next_guard = time.monotonic() + GUARD_INTERVAL
    # system_server reads the wait when a preload starts; set it before that.
    preloading = extend_zygote_preload(config, deadline=deadline) if software_emulation else None
    while time.monotonic() < deadline:
        try:
            completed = adb(config, 'shell', 'getprop sys.boot_completed', capture_output=True,
                            text=True, timeout=15, deadline=deadline)
            if completed.returncode == 0 and completed.stdout.strip() == '1':
                break
        except subprocess.TimeoutExpired:
            pass
        if software_emulation and time.monotonic() >= next_guard:
            # A restarted guest starts the service again; pause it on every
            # boot, without adding a root shell to every slow poll.
            held = guard_slow_boot(config, deadline=deadline) or held
            preloading = extend_zygote_preload(config, preloading, deadline=deadline)
            next_guard = time.monotonic() + GUARD_INTERVAL
        time.sleep(3)
    else:
        raise RuntimeError(f'Boot did not finish within {wait // 60} minutes. '
                           'Inspect logs/emulator-current.log.')
    if held:
        release_boot_monitor(config)
    if software_emulation:
        wait_for_framework(config, deadline, wait, preloading)
    return manager_apk, result


def setup(config, manager_apk, result, bypass_oobe, rotate_window):
    """Post-boot userspace, defaults and modules; every step is safe to repeat."""
    if is_os4():
        from apply_kernelsu_update import install as update_ksu
        current_ksu = update_ksu(config, ROOT)
        print('KernelSU userspace checked: ' + str(current_ksu), flush=True)
    build = ROOT / 'local/build.json'
    metadata = json.loads(build.read_text()) if build.is_file() else {}
    source = metadata.get('source')
    outcomes = {}
    if source == 'official-hongkong-ota':
        from os4_defaults import apply_runtime
        apply_runtime(config, managed=True)
    elif source == 'official-yingtian-ota':
        from os4_pad import apply_runtime, align_window
        apply_runtime(config, managed=True)
        if rotate_window:
            align_window(config)
    if is_os4():
        migrate_boot_service_helpers(config)
        # Both OS4 variants install the same two module artifacts. Guest
        # services select individual recipes by content and capability.
        from apply_native_compat import install as install_native_compat
        from core_context import load as load_core_context
        outcomes['core'] = install_native_compat(config, platform_context=load_core_context(ROOT))
        from apply_app_compat import install_prebuilt as install_apps
        outcomes['apps'] = install_apps(config, workspace=ROOT)
    if bypass_oobe:
        skip_oobe(config)
    manager = adb(config, 'shell', 'pm path me.weishu.kernelsu', capture_output=True, text=True, timeout=15)
    if 'package:' not in manager.stdout:
        apk = manager_apk
        if build.is_file() and json.loads(build.read_text()).get('source') == 'official-yingtian-ota':
            # MIUI's fresh tablet setup rejects shell installs; use verified KernelSU root.
            remote = '/data/local/tmp/hyperos-avd-ksu.apk'
            adb(config, 'push', str(apk), remote, check=True, capture_output=True, timeout=30)
            try:
                adb(config, 'shell', 'su -W -c ' + shlex.quote('pm install -r ' + remote),
                    check=True, timeout=60)
            finally:
                adb(config, 'shell', 'rm -f ' + remote, timeout=15)
        else:
            adb(config, 'install', '--no-incremental', str(apk), check=True, timeout=60)
    (ROOT / 'local').mkdir(exist_ok=True)
    (ROOT / 'local/last-boot.json').write_text(json.dumps(
        {'name': config['name'], 'serial': f"emulator-{config['port']}",
         'validated_at': datetime.now().astimezone().isoformat(), 'root': result.stdout,
         'patch_outcomes': outcomes}, indent=2) + '\n')
    print(f"HyperOS is ready: emulator-{config['port']}, KernelSU root, SELinux Enforcing.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--headless', action='store_true')
    parser.add_argument('--diagnostic', action='store_true',
                        help='Include verbose Emulator and guest kernel output in the host log')
    parser.add_argument('--no-host-color-fix', action='store_true',
                        help='Disable the OS4 macOS sRGB window tag for this launch')
    parser.add_argument('--no-host-trackpad', action='store_true',
                        help='Disable macOS two-finger touch scrolling for this launch')
    parser.add_argument('--skip-oobe', action='store_true',
                        help='Skip Xiaomi provisioning and open the native launcher')
    parser.add_argument('--gpu', choices=sorted(host_platform.GPU_MODES),
                        help='Emulator GPU mode (default: host on macOS, swiftshader_indirect on Linux; '
                             'or set HYPEROS_AVD_GPU)')
    args = parser.parse_args()
    host = host_check()
    acceleration, warning = host_platform.acceleration(host)
    # Guest commands issued by this launch, including a storage repair boot
    # started by prepare_userdata, inherit the scale.
    os.environ['HYPEROS_AVD_TIMEOUT_SCALE'] = str(host_platform.software_timeout_scale(acceleration))
    config = runtime()
    port_free(config['port'])
    if not (ROOT / 'images/userdata.img').is_file():
        raise RuntimeError('Run Setup.command with the release manifest first.')
    # Refresh relocated paths before every cold start; collision checks protect other AVDs.
    configure(Path(config['sdk']), config['name'], config['port'])
    from kernelsu_release import available as current_ksu_available
    if not (is_os4() and current_ksu_available(ROOT)):
        fetch_ksu(['ksud-aarch64-linux-android', 'KernelSU_v3.3.0_32601-release.apk'])
    prepare_userdata(config)
    logs = ROOT / 'logs'
    logs.mkdir(exist_ok=True)
    log = logs / 'emulator-current.log'
    avd_config = ROOT / 'avd' / (config['name'] + '.avd') / 'config.ini'
    properties = dict(line.split('=', 1) for line in avd_config.read_text().splitlines() if '=' in line)
    memory = str(int(properties.get('hw.ramSize', '2560')))
    build = ROOT / 'local/build.json'
    cores = str(int(properties.get('hw.cpu.ncore', '2')))
    if warning:
        print('Warning: ' + warning, flush=True)
    command = [str(Path(config['sdk']).resolve() / 'emulator/emulator'), '-avd', config['name'],
               '-sysdir', str(ROOT / 'images'), '-port', str(config['port']),
               '-no-snapshot-load', '-no-snapshot-save', *acceleration,
               '-gpu', host_platform.gpu_mode(host, args.gpu), '-memory', memory, '-cores', cores]
    if args.diagnostic:
        command += ['-show-kernel', '-verbose']
    if is_os4():
        command += host_platform.crash_report_options(Path(config['sdk']).resolve(), host)
        from host_adb import adapter
        command += ['-adb-path', str(adapter(Path(config['sdk']), f"emulator-{config['port']}"))]
    if build.is_file():
        # The guest supports batched updates; gfxstream also masks inline uniform
        # blocks in this mode, avoiding the observed MoltenVK descriptor crash.
        image_build = json.loads(build.read_text())
        command += vulkan_features(image_build)
        from rear_display_config import runtime_options
        command += runtime_options(image_build)
    if args.headless:
        command += ['-no-window']
    if host_platform.software_emulation(acceleration):
        # The boot animation alone costs the guest CPU minutes under TCG.
        command += ['-no-boot-anim']
    command += host_platform.qemu_options(acceleration)
    from host_color import environment
    hooks = host_platform.host_hooks_supported(host)
    launch_environment = environment(ROOT, config['name'],
                                     enabled=hooks and not (args.headless or args.no_host_color_fix),
                                     multi_display=hooks and not args.headless,
                                     trackpad=hooks and not (args.headless or args.no_host_trackpad),
                                     emulator=host_platform.qemu_binary(Path(config['sdk']).resolve(), host))
    from host_launch import start
    process = start(ROOT, config, command, launch_environment, log)
    print(f"Starting {config['name']} (PID {process.pid}, {process.service}). Log: {log}", flush=True)
    # The emulator stays running if setup fails; evidence and userdata are retained.
    initialize(config, bypass_oobe=args.skip_oobe, rotate_window=not args.headless,
               wait=host_platform.boot_timeout(acceleration),
               software_emulation=host_platform.software_emulation(acceleration))


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error))
