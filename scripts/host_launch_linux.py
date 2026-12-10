"""Start an owned Emulator in its own Linux session, detached from the caller.

Linux has no per-user GUI launchd domain. The Emulator runs as a new session
leader so closing the terminal does not stop it. A private ownership record
identifies the running process by PID, kernel start time and command digest;
an active owned Emulator is never stopped, replaced or restarted.
"""
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

from host_launch import LABEL_PREFIX, owned_directory, owned_file, write_private

STARTUP_GRACE = 3.0


@dataclass(frozen=True)
class SessionResult:
    pid: int
    service: str


def command_digest(command):
    return hashlib.sha256(json.dumps(command, separators=(',', ':')).encode()).hexdigest()


def process_start_time(pid, proc=Path('/proc')):
    """Kernel start time in clock ticks, or None when the PID is gone."""
    try:
        data = (Path(proc) / str(pid) / 'stat').read_text()
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None
    # The command name may contain spaces or parentheses; fields follow the last ')'.
    fields = data[data.rfind(')') + 2:].split()
    if len(fields) < 20 or not fields[19].isdigit():
        return None
    return int(fields[19])


def process_command(pid, proc=Path('/proc')):
    try:
        raw = (Path(proc) / str(pid) / 'cmdline').read_bytes()
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None
    return [part.decode(errors='surrogateescape') for part in raw.split(b'\0') if part]


def record_active(record, proc=Path('/proc')):
    """True only when the recorded PID is still the same owned Emulator process."""
    pid, started = record.get('pid'), record.get('start_time')
    if type(pid) is not int or pid <= 0 or type(started) is not int:
        return False
    if process_start_time(pid, proc) != started:
        return False
    current = process_command(pid, proc)
    # The SDK launcher may re-exec itself; keep the owned AVD/port binding.
    return bool(current) and all(value in current for value in (record['name'], str(record['port'])))


def read_record(path):
    if not path.exists() and not path.is_symlink():
        return None
    owned_file(path)
    if path.stat().st_size > 65536:
        raise RuntimeError('Oversized Emulator session record was preserved: ' + str(path))
    try:
        record = json.loads(path.read_text())
    except ValueError as error:
        raise RuntimeError('Invalid Emulator session record was preserved: ' + str(path)) from error
    if not isinstance(record, dict) or record.get('schema') != 1:
        raise RuntimeError('Unknown Emulator session record was preserved: ' + str(path))
    return record


# AGENTS.md: hosts below 24 GiB of physical memory run one AVD at a time.
CONCURRENT_MEMORY_LIMIT = 24 * 1024**3
MEMORY_BLOCKS = Path('/sys/devices/system/memory')


def physical_memory(proc=Path('/proc'), blocks=MEMORY_BLOCKS):
    """Installed RAM in bytes: online memory blocks, else MemTotal, else None.

    MemTotal excludes firmware and kernel reservations, so a 24 GiB host reports
    less; the online memory blocks add up to the configured capacity.
    """
    try:
        size = int((Path(blocks) / 'block_size_bytes').read_text().strip(), 16)
        online = sum(1 for state in Path(blocks).glob('memory*/online')
                     if state.read_text().strip() == '1')
        if size > 0 and online:
            return size * online
    except (OSError, ValueError):
        pass
    try:
        for line in (Path(proc) / 'meminfo').read_text().splitlines():
            if line.startswith('MemTotal:'):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def running_emulators(proc=Path('/proc')):
    """(pid, AVD name or '?') of Android Emulator processes visible on this host."""
    found = []
    try:
        entries = list(Path(proc).iterdir())
    except OSError:
        return found
    for entry in entries:
        if not entry.name.isdigit():
            continue
        command = process_command(entry.name, proc)
        if not command:
            continue
        program = Path(command[0]).name
        if program != 'emulator' and not program.startswith('qemu-system-'):
            continue
        name = None
        if '-avd' in command and command.index('-avd') + 1 < len(command):
            name = command[command.index('-avd') + 1]
        name = name or next((value[1:] for value in command[1:] if value.startswith('@') and len(value) > 1), None)
        if program.startswith('qemu-system-') and name is None and '-android-hw' not in command:
            continue  # Plain QEMU, not an Android Emulator child.
        found.append((int(entry.name), name or '?'))
    return sorted(found)


def check_single_instance(proc=Path('/proc'), blocks=MEMORY_BLOCKS):
    """Refuse a second concurrent AVD on hosts below the memory limit; stop nothing.

    It runs before the new Emulator exists, so any running Emulator counts,
    whatever its name or registry.
    """
    memory = physical_memory(proc, blocks)
    if memory is not None and memory >= CONCURRENT_MEMORY_LIMIT:
        return
    others = running_emulators(proc)
    if others:
        listed = ', '.join(f'{name} (PID {pid})' for pid, name in others)
        raise RuntimeError('Another Emulator is already running: ' + listed + '. Hosts with less than '
                           '24 GiB of memory run one AVD at a time; shut it down first. '
                           'No process was stopped.')


def archive_log(log):
    """Keep the previous log, including a macOS-created bridge link, as history."""
    if not log.exists() and not log.is_symlink():
        return
    info = log.lstat()
    if info.st_uid != os.getuid() or info.st_nlink != 1:
        raise RuntimeError('Refused an unowned or aliased Emulator log: ' + str(log))
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    archive = log.parent / ('emulator-' + stamp + '.log')
    if archive.exists() or archive.is_symlink():
        raise RuntimeError('Emulator log archive path already exists; evidence was preserved.')
    log.rename(archive)


def start(directory, root, name, port, avd, executable, command, environment, log,
          proc=Path('/proc'), popen=None, clock=None, sleep=None, blocks=MEMORY_BLOCKS):
    popen = popen or subprocess.Popen
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    owned_directory(directory, private=True)
    label = LABEL_PREFIX + hashlib.sha256(str(avd).encode()).hexdigest()[:24]
    service = 'session/' + label
    path = directory / (label + '.session.json')
    previous = read_record(path)
    if previous is not None:
        if previous.get('workspace') != str(root) or previous.get('avd') != str(avd):
            raise RuntimeError('Emulator session record belongs to another workspace; it was preserved.')
        if record_active(previous, proc):
            raise RuntimeError(f"This Emulator is already running (PID {previous['pid']}); "
                               'no process was stopped.')
    check_single_instance(proc, blocks)
    archive_log(log)
    descriptor = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'ab') as output:
        process = popen(command, env=environment, stdin=subprocess.DEVNULL, stdout=output,
                        stderr=subprocess.STDOUT, cwd=str(directory), start_new_session=True,
                        close_fds=True)
    started = process_start_time(process.pid, proc)
    record = {'schema': 1, 'uid': os.getuid(), 'label': label, 'workspace': str(root),
              'name': name, 'port': port, 'avd': str(avd), 'executable': str(executable),
              'pid': process.pid, 'start_time': started, 'command_sha256': command_digest(command),
              'log': str(log)}
    expected = None
    if path.exists():
        expected = hashlib.sha256(path.read_bytes()).hexdigest()
    write_private(path, (json.dumps(record, sort_keys=True) + '\n').encode(), expected=expected)
    deadline = clock() + STARTUP_GRACE
    while clock() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f'Emulator exited during startup (code {process.returncode}); '
                               'inspect ' + str(log))
        sleep(0.2)
    return SessionResult(process.pid, service)
