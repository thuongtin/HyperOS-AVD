"""Host platform detection and per-host Emulator policy.

Release images are arm64-v8a guests and do not depend on the host OS. Only the
host layer (SDK location, Emulator binaries, acceleration, GPU mode, process
supervision and window hooks) differs between Apple Silicon macOS and Linux
arm64 (aarch64).
"""
import filecmp
import os
from pathlib import Path
import platform
import re
import shutil

MACOS = 'macos-arm64'
LINUX = 'linux-arm64'
ARM64_MACHINES = frozenset({'arm64', 'aarch64'})
QEMU_HOST_DIRECTORY = {MACOS: 'darwin-aarch64', LINUX: 'linux-aarch64'}
# swiftshader_indirect renders GLES and Vulkan on the CPU, so it works on any
# Linux host, including headless servers and VMs without a GPU.
DEFAULT_GPU = {MACOS: 'host', LINUX: 'swiftshader_indirect'}
GPU_MODES = frozenset({'auto', 'host', 'swiftshader_indirect', 'guest', 'angle_indirect'})
KVM_DEVICE = '/dev/kvm'
BOOT_TIMEOUT = 300
TCG_QEMU_OPTIONS = ('-qemu', '-cpu', 'max', '-machine', 'gic-version=3')
TCG_BOOT_TIMEOUT = 4 * 3600
# Right after a TCG first boot the guest stays saturated for hours (setup wizard
# rendering, post-boot work); installing the KernelSU manager APK alone took
# 30-50 minutes on a 4-core host. Guest commands get the largest allowed scale.
TCG_TIMEOUT_SCALE = 100
# HyperOS BootMonitor runs inside the hypsys_system service and reboots a guest
# whose boot is still running after about 20 minutes, which software emulation
# cannot meet. Its own switches live under /cache, which SELinux keeps it from
# reading on the emulator, so TCG launches pause the service until boot completes.
TCG_BOOT_MONITOR_SERVICE = 'hypsys_system'
# Runtime-only properties for a TCG boot (set with resetprop, never persisted):
# the framework watchdog kills system_server while PackageManager's first scan
# blocks its main thread, and Android scales its watchdog and ANR timeouts by
# ro.hw_timeout_multiplier (normally set by slow virtual devices). Boot-time
# dexopt after an install or upgrade takes hours under TCG; apps are compiled
# by the regular background dexopt job instead. Slow-boot restarts of
# system_server must never escalate RescueParty to a userdata wipe prompt; the
# runtime value is not written to persistent storage.
TCG_BOOT_PROPERTIES = (
    ('ro.hw_timeout_multiplier', '30'),
    ('pm.dexopt.boot-after-ota', 'skip'),
    ('pm.dexopt.boot-after-mainline-update', 'skip'),
    ('persist.sys.disable_rescue', 'true'),
)
# system_server waits 15 s for an app or WebView zygote to preload, a limit
# that ro.hw_timeout_multiplier does not scale. Under TCG the WebView preload
# alone takes longer, and the failed wait crashes system_server (WebViewZygote
# NullPointerException) on every start. The ActivityManager shell command
# below changes the wait for one system_server process only; nothing persists.
TCG_ZYGOTE_PRELOAD_TIMEOUT_MS = 15000 * 30
TCG_WARNING = ('/dev/kvm is not available; the Emulator falls back to software CPU emulation '
               '(TCG). This mode is for boot validation only: the guest boots in about 1.5 hours, '
               'but post-boot setup (Core compatibility module) is not reliable. Use a host with '
               'KVM for a working instance.')

# Files whose behavior is host-specific. A release runtime that predates Linux
# support may run on Linux through the installer's own copy of these files only
# when every other runtime file is byte-identical (see select_runtime).
HOST_SUPPORT_MARKER = 'scripts/host_platform.py'
HOST_LAYER = frozenset({
    'Install.command', 'install.sh', 'Install-Linux.sh', 'Start.sh',
    'scripts/common.py', 'scripts/host_adb.py', 'scripts/host_color.py',
    'scripts/host_launch.py', 'scripts/host_launch_linux.py', 'scripts/host_platform.py',
    'scripts/launch.py', 'scripts/manage.py', 'scripts/package_installer.py',
    'scripts/package_release.py',
})
RUNTIME_TREES = ('scripts', 'modules', 'config', 'native')


def current(system=None, machine=None):
    """Return the supported host identity or explain why this host is refused."""
    system = platform.system() if system is None else system
    machine = (platform.machine() if machine is None else machine).lower()
    if machine in ARM64_MACHINES:
        if system == 'Darwin':
            return MACOS
        if system == 'Linux':
            return LINUX
    raise RuntimeError('HyperOS-AVD supports Apple Silicon macOS and Linux arm64 (aarch64) hosts only; '
                       f'this host is {system} {machine}.')


def private_umask():
    """Never create group/other-writable state.

    Ownership checks refuse group-writable directories. Many Linux
    distributions default to umask 002, so keep any stricter user mask and
    always clear group and other write permission.
    """
    previous = os.umask(0o022)
    os.umask(previous | 0o022)
    return previous | 0o022


def default_sdk_paths(host, home=None):
    """Android Studio's default SDK location on each host."""
    home = Path.home() if home is None else Path(home)
    if host == MACOS:
        return [home / 'Library/Android/sdk']
    return [home / 'Android/Sdk', home / 'Android/sdk']


def sdk_hint(host):
    if host == LINUX:
        return ('Install a linux-aarch64 Android Emulator and an arm64 adb into one SDK '
                '(see docs/linux-arm64.md), or set ANDROID_SDK_ROOT.')
    return 'Install Android Studio Emulator and Platform-Tools, or set ANDROID_SDK_ROOT.'


def install_hint(host, formula):
    if host == LINUX:
        return f'Install it with your package manager, for example: sudo apt install {formula}'
    return f'Install it with: brew install {formula}'


def tool_directories(host):
    """System directories that may be absent from a non-root PATH."""
    if host == LINUX:
        return [Path('/usr/sbin'), Path('/sbin')]
    return []


def qemu_binary(sdk, host):
    return Path(sdk) / 'emulator/qemu' / QEMU_HOST_DIRECTORY[host] / 'qemu-system-aarch64'


def kvm_usable(device=KVM_DEVICE):
    return os.path.exists(device) and os.access(device, os.R_OK | os.W_OK)


def acceleration(host, kvm=None):
    """Return Emulator acceleration options and an optional user warning."""
    if host == MACOS:
        return ['-accel', 'on'], None
    if kvm is None:
        kvm = kvm_usable()
    if kvm:
        return ['-accel', 'on'], None
    return ['-accel', 'off'], TCG_WARNING


def boot_monitor_restore(service=None, limit=None):
    """Guest shell command that restarts the paused service once boot completes.

    It runs detached inside the guest, so the service comes back even when the
    launcher is cancelled or times out, and it gives up after the same boot
    wait the launcher uses (HYPEROS_AVD_BOOT_TIMEOUT included).
    """
    import shlex
    service = TCG_BOOT_MONITOR_SERVICE if service is None else service
    limit = boot_timeout(['-accel', 'off']) if limit is None else limit
    polls = (limit + 9) // 10
    loop = (f'i=0; while [ "$(getprop sys.boot_completed)" != 1 ] && [ $i -lt {polls} ]; '
            f'do sleep 10; i=$((i+1)); done; start {service}')
    return f'setsid sh -c {shlex.quote(loop)} </dev/null >/dev/null 2>&1 &'


def software_emulation(acceleration_options):
    """True when the Emulator runs on TCG instead of a hypervisor."""
    return list(acceleration_options) == ['-accel', 'off']


def qemu_options(acceleration_options):
    """QEMU arguments that must close the Emulator command line.

    On arm64 hosts the Emulator always asks QEMU for '-cpu host' and the host
    GIC, which exist only with KVM. Software emulation needs an emulated CPU
    and GICv3 instead. Everything after '-qemu' goes to QEMU, so callers append
    this list last.
    """
    if software_emulation(acceleration_options):
        return list(TCG_QEMU_OPTIONS)
    return []


def timeout_scale(environment=None):
    """Multiplier for per-command guest timeouts (HYPEROS_AVD_TIMEOUT_SCALE, 1-100)."""
    environment = os.environ if environment is None else environment
    value = environment.get('HYPEROS_AVD_TIMEOUT_SCALE', '1')
    if not value.isdigit() or not 1 <= int(value) <= 100:
        raise RuntimeError('HYPEROS_AVD_TIMEOUT_SCALE must be an integer from 1 to 100.')
    return int(value)


def software_timeout_scale(acceleration_options, environment=None):
    """Default guest command multiplier for this launch, unless the user chose one."""
    environment = os.environ if environment is None else environment
    if 'HYPEROS_AVD_TIMEOUT_SCALE' in environment:
        return timeout_scale(environment)
    return TCG_TIMEOUT_SCALE if software_emulation(acceleration_options) else 1


class guest_timeout_scale:
    """Apply the default guest command scale for a helper boot, then restore it.

    A scale chosen by the user or an enclosing launch is kept unchanged.
    """

    def __init__(self, acceleration_options, environment=None):
        self.environment = os.environ if environment is None else environment
        self.acceleration_options = acceleration_options
        self.added = False

    def __enter__(self):
        if 'HYPEROS_AVD_TIMEOUT_SCALE' not in self.environment:
            self.environment['HYPEROS_AVD_TIMEOUT_SCALE'] = str(
                software_timeout_scale(self.acceleration_options, self.environment))
            self.added = True
        return int(self.environment['HYPEROS_AVD_TIMEOUT_SCALE'])

    def __exit__(self, *_):
        if self.added:
            self.environment.pop('HYPEROS_AVD_TIMEOUT_SCALE', None)
        return False


def boot_timeout(acceleration_options, environment=None):
    """Seconds to wait for ADB and boot; software emulation needs far longer."""
    environment = os.environ if environment is None else environment
    value = environment.get('HYPEROS_AVD_BOOT_TIMEOUT')
    if value:
        if not value.isdigit() or not 60 <= int(value) <= 86400:
            raise RuntimeError('HYPEROS_AVD_BOOT_TIMEOUT must be 60-86400 seconds.')
        return int(value)
    return TCG_BOOT_TIMEOUT if software_emulation(acceleration_options) else BOOT_TIMEOUT


def gpu_mode(host, requested=None):
    """Honor an explicit GPU choice; otherwise use the host's safe default."""
    value = requested or os.environ.get('HYPEROS_AVD_GPU') or DEFAULT_GPU[host]
    if value not in GPU_MODES:
        raise RuntimeError('Unsupported Emulator GPU mode: ' + value + '. Use one of: '
                           + ', '.join(sorted(GPU_MODES)) + '.')
    return value


def emulator_supports(sdk, option, runner=None):
    """Probe the installed Emulator's -help; user-provided Linux builds vary in version."""
    import subprocess
    runner = subprocess.run if runner is None else runner
    executable = Path(sdk) / 'emulator/emulator'
    try:
        result = runner([str(executable), '-help'], stdin=subprocess.DEVNULL, capture_output=True,
                        text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    pattern = re.compile(r'^\s+' + re.escape(option) + r'(?:\s|$)', re.MULTILINE)
    return bool(pattern.search(result.stdout + result.stderr))


def crash_report_options(sdk, host, probe=None):
    """Disable crash uploads; older Linux builds lack -crash-report-mode."""
    if host == MACOS or (probe or emulator_supports)(sdk, '-crash-report-mode'):
        return ['-crash-report-mode', 'never']
    return []


def headless_options(host, sdk):
    """Acceleration, GPU and crash options for installer-owned helper boots."""
    return [*acceleration(host)[0], '-gpu', gpu_mode(host), *crash_report_options(sdk, host)]


def closing_options(host):
    """QEMU passthrough for installer-owned helper boots; append last."""
    return qemu_options(acceleration(host)[0])


def host_hooks_supported(host):
    """The sRGB, trackpad and rear-display window hooks are macOS dylibs."""
    return host == MACOS


def copy_command(host, source, target):
    """Copy-on-write clone command for the host filesystem, with plain-copy fallback by caller."""
    if host == MACOS:
        return ['cp', '-c', '-p', str(source), str(target)]
    return ['cp', '--reflink=auto', '--preserve=mode,timestamps', str(source), str(target)]


def supports_host(runtime):
    return (Path(runtime) / HOST_SUPPORT_MARKER).is_file()


def _runtime_files(root):
    root = Path(root)
    found = set()
    for name in ('Install.command', 'Install-Linux.sh', 'install.sh'):
        if (root / name).is_file():
            found.add(name)
    for tree in RUNTIME_TREES:
        base = root / tree
        if base.is_dir():
            for path in base.rglob('*'):
                if '__pycache__' in path.parts:
                    continue
                if path.is_file() or path.is_symlink():
                    found.add(path.relative_to(root).as_posix())
    return found


def guest_differences(runtime, installer):
    """List non-host runtime files that differ between a release and this installer."""
    runtime, installer = Path(runtime), Path(installer)
    bundled, own = _runtime_files(runtime), _runtime_files(installer)
    differences = []
    for name in sorted(bundled | own):
        if name in HOST_LAYER:
            continue
        left, right = runtime / name, installer / name
        if (name not in bundled or name not in own or left.is_symlink() or right.is_symlink()
                or not filecmp.cmp(left, right, shallow=False)):
            differences.append(name)
    return differences


def select_runtime(runtime, installer, host=None):
    """Choose the runtime tree that can drive this host.

    macOS always uses the release's own verified runtime. On Linux a release
    runtime that already contains host support is used as is. An older release
    runtime runs through the installer's tree only when every guest-side file
    (patches, modules, catalogs, configs) is byte-identical, so the firmware
    logic stays exactly the one that shipped with the release.
    """
    host = current() if host is None else host
    runtime = Path(runtime)
    if host == MACOS or supports_host(runtime):
        return runtime
    installer = Path(installer)
    if runtime.resolve() == installer.resolve():
        return runtime
    if not supports_host(installer):
        raise RuntimeError('This installer has no Linux host support.')
    differences = guest_differences(runtime, installer)
    if differences:
        raise RuntimeError('This release runtime predates Linux support and its firmware logic differs '
                           'from this installer (' + ', '.join(differences[:5])
                           + (', ...' if len(differences) > 5 else '')
                           + '). Use a release or installer built for the same firmware revision.')
    return installer


def overlay_installer(runtime, installer, host=None):
    """Return the installer path to record when it must drive this runtime, else None.

    Unlike select_runtime this never raises: an incompatible runtime is
    reported when it is started, with the same explanation.
    """
    host = current() if host is None else host
    runtime, installer = Path(runtime), Path(installer)
    if (host == MACOS or supports_host(runtime) or not supports_host(installer)
            or runtime.resolve() == installer.resolve() or guest_differences(runtime, installer)):
        return None
    return str(installer)


def which(name, host):
    found = shutil.which(name)
    if found:
        return found
    for directory in tool_directories(host):
        path = directory / name
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None
