# SPDX-License-Identifier: GPL-2.0-or-later
"""This computer: which emulators run, what they take, and whether another machine fits beside them.

A machine that this library starts reserves cores and memory first. Emulators that something else started (the app, QEMU,
Snow, another session) count with what they take. What does not fit waits, and then is refused: an emulator that has to
wait for a core gives wrong timings, and tests with a time limit fail for no reason of their own.
"""
import contextlib, ctypes, ctypes.util, dataclasses, fcntl, functools, json, math, os, pathlib, re, shutil, subprocess, time

HOME = pathlib.Path.home()
STATE = pathlib.Path(os.environ.get('PTOLEMY_STATE') or HOME / '.ptolemy-python')
RUNS = STATE / 'run'
EMULATOR = re.compile(r'(?:^|/)(Ptolemy Engine|ptolemy-engine|qemu-system-\S+|snowemu|snow_frontend_\S+)(?= |$)')
MB, GB = 1 << 20, 1 << 30
OVERHEAD = 512 * MB  # an engine besides the guest's own memory: translated code, frames, disk cache

_c = ctypes.CDLL(ctypes.util.find_library('c'), use_errno=True)


class Error(Exception):
    """What went wrong, for a person to read."""


class Busy(Error):
    """The machine does not fit beside what runs on this computer."""


def _sysctl(name, kind=ctypes.c_uint64):
    v, n = kind(), ctypes.c_size_t(ctypes.sizeof(kind))
    if _c.sysctlbyname(name.encode(), ctypes.byref(v), ctypes.byref(n), None, 0): return None
    return v.value


# --- what one process has used -------------------------------------------------------------------------------------

_USAGE = ('uuid0 uuid1 user system pkg interrupt pageins wired resident footprint start exit c_user c_system c_pkg c_int c_page '
          'c_elapsed read written q0 q1 q2 q3 q4 q5 q6 billed serviced logical lifetime instructions cycles be se interval runnable flags').split()


class _Rusage(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint64) for n in _USAGE] + [('room', ctypes.c_uint64 * 32)]


class _Timebase(ctypes.Structure):
    _fields_ = [('numer', ctypes.c_uint32), ('denom', ctypes.c_uint32)]


@functools.cache
def _tick():
    t = _Timebase(); _c.mach_timebase_info(ctypes.byref(t))
    return t.numer / t.denom / 1e9


@dataclasses.dataclass(frozen=True)
class Usage:
    """Of a process since its start, in seconds: cpu, waited (ready to run, but every core was taken) and at (now)."""
    at: float
    cpu: float
    waited: float
    memory: int

    def since(self, before):
        """(cores used, the share of the time that its threads were ready to run and waited for a core)"""
        cpu, waited = self.cpu - before.cpu, max(0., self.waited - before.waited)
        return cpu / max(1e-9, self.at - before.at), waited / (cpu + waited) if cpu + waited > 0 else 0.


def usage(pid):
    r = _Rusage()
    if _c.proc_pid_rusage(pid, 4, ctypes.byref(r)): raise ProcessLookupError(pid)
    cpu = r.user + r.system
    return Usage(time.monotonic(), cpu * _tick(), max(0, r.runnable - cpu) * _tick(), max(r.resident, r.footprint))


def alive(pid):
    if not pid: return False
    try: os.kill(pid, 0)
    except ProcessLookupError: return False
    except PermissionError: return True
    return not _c.proc_pid_rusage(pid, 4, ctypes.byref(_Rusage()))  # it fails for a zombie, which kill still finds


# --- this computer -------------------------------------------------------------------------------------------------

def _busy_ticks():
    v, n = (ctypes.c_uint32 * 4)(), ctypes.c_uint32(4)
    _c.mach_host_self.restype = ctypes.c_uint32
    _c.host_statistics(_c.mach_host_self(), 3, v, ctypes.byref(n))  # user, system, idle, nice; 100 a second and core
    return v[0] + v[1] + v[3], sum(v)


@dataclasses.dataclass(frozen=True)
class Emulator:
    pid: int
    name: str
    cores: float  # reserved, or what it takes when it reserved nothing
    used: float  # cores, now
    waited: float  # the share of its working time that it waited for a core, now
    memory: int  # bytes, now
    to_come: int  # bytes of the guest's memory that it has not touched yet
    run: pathlib.Path | None  # this library's folder for it
    exclusive: bool = False


def _reservations():
    for f in RUNS.glob('*/machine.json'):
        try: r = json.loads(f.read_text())
        except (OSError, ValueError): continue
        if alive(r.get('pid')) or (not r.get('pid') and alive(r.get('owner'))): yield f.parent, r


def _processes():
    out = subprocess.run(['ps', '-Axww', '-o', 'pid=,command='], capture_output=True, text=True, errors='replace').stdout
    for line in out.splitlines():
        pid, _, command = line.strip().partition(' ')
        m = EMULATOR.search(command.split(' -')[0])
        if m: yield int(pid), m[1], command


def _demand(pid, kind, command):
    """Cores and memory that an emulator without a reservation was started with; None where its arguments do not say."""
    if 'tolemy' in kind:
        env = subprocess.run(['ps', 'eww', '-o', 'command=', '-p', str(pid)], capture_output=True, text=True, errors='replace').stdout
        n = lambda key, other: int(m[1]) if (m := re.search(rf' {key}=(\d+)', env)) else other
        ram = re.search(r'--ram-mb (\d+)', command)
        return n('PT_CPUS', 1) * n('PT_CPU_SPEED', 100) / 100, (int(ram[1]) if ram else 2048) * MB
    ram = re.search(r' -m (?:size=)?(\d+)([MG]?)', command)
    return None, int(ram[1]) * (GB if ram[2] == 'G' else MB) if ram else 0


@dataclasses.dataclass(frozen=True)
class Host:
    cores: int  # the performance cores, or all of them where they are alike
    small: int  # efficiency cores
    keep: int  # left for this computer's other work
    memory: int
    memory_free: int  # what macOS can hand out without swapping
    memory_keep: int
    other: float  # cores that programs which are no emulators take, now
    emulators: tuple

    @property
    def free(self):
        """Cores that another machine can count on."""
        return self.cores - self.keep - sum(e.cores for e in self.emulators) - max(0., self.other - self.small - self.keep)

    @property
    def free_memory(self):
        return self.memory_free - self.memory_keep - sum(e.to_come for e in self.emulators)

    def __str__(self):
        lines = [f'{self.cores} cores ({self.keep} kept, {max(0., self.free):.1f} free for a machine), other programs take {self.other:.1f}; '
                 f'{self.memory / GB:.0f} GB, {max(0, self.free_memory) / GB:.1f} free for a machine']
        if self.emulators: lines.append(f'{"PID":>7} {"RESERVED":>8} {"CORES":>6} {"WAITED":>6} {"MEMORY":>8}  NAME')
        return '\n'.join(lines + [f'{e.pid or "-":>7} {e.cores:8.2f} {e.used:6.2f} {e.waited:6.0%} {e.memory / GB:5.1f} GB  {e.name}' for e in self.emulators])


def look(sample=.5):
    """What runs now, measured for so many seconds."""
    found = list(_processes()); reserved = {r['pid']: (f, r) for f, r in _reservations() if r.get('pid')}
    before = {}
    for pid, *_ in found:
        with contextlib.suppress(ProcessLookupError): before[pid] = usage(pid)
    b0, a0 = _busy_ticks(); time.sleep(sample); b1, a1 = _busy_ticks()
    small = _sysctl('hw.perflevel1.logicalcpu', ctypes.c_int32) or 0
    cores = _sysctl('hw.perflevel0.logicalcpu', ctypes.c_int32) or os.cpu_count()
    emulators = []
    for pid, kind, command in found:
        try: now = usage(pid)
        except ProcessLookupError: continue
        if pid not in before: continue
        used, waited = now.since(before[pid])
        run, r = reserved.get(pid, (None, None))
        if r: want, ram, name = r['cores'], r['memory'], r['name']
        else:
            want, ram = _demand(pid, kind, command)
            name = kind if 'tolemy' not in kind else 'Ptolemy'
            if m := re.search(r' -name (\S+)', command): name += ' ' + m[1]
            if m := re.search(r'/Installations/([0-9A-F]{8})', command): name += ' ' + installed_name(m[1])
        emulators.append(Emulator(pid, name, max(1., used) if want is None else max(want, used), used, waited, now.memory,
                                  max(0, ram - now.memory), run, bool(r and r.get('exclusive'))))
    for f, r in _reservations():  # just being started
        if not r.get('pid'): emulators.append(Emulator(0, r['name'], r['cores'], 0., 0., 0, r['memory'], f, bool(r.get('exclusive'))))
    busy = (b1 - b0) / max(1, a1 - a0) * (cores + small)
    memory = _sysctl('hw.memsize')
    return Host(cores, small, int(os.environ.get('PTOLEMY_KEEP_CORES', 2)), memory,
                memory * (_sysctl('kern.memorystatus_level', ctypes.c_int32) or 50) // 100, max(4 * GB, memory // 8),
                max(0., busy - sum(e.used for e in emulators)), tuple(emulators))


def installed_name(start):
    for f in (HOME / 'Library/Application Support/Ptolemy/Installations').glob(f'{start}*.ptolemy/installation.json'):
        with contextlib.suppress(OSError, ValueError): return json.loads(f.read_text()).get('name', start)
    return start


@contextlib.contextmanager
def _lock():
    RUNS.mkdir(parents=True, exist_ok=True); STATE.chmod(0o700)
    with open(STATE / 'lock', 'w') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _obstacle(h, cores, memory, exclusive):
    """Why it does not fit now, or None."""
    who = ', '.join(f'{e.name} ({e.pid or "starting"}): {e.cores:.1f} cores, {(e.memory + e.to_come) / GB:.1f} GB' for e in h.emulators) or 'no emulator'
    if any(e.exclusive for e in h.emulators): return f'a machine runs that asked to be alone. Running: {who}'
    if exclusive and (h.emulators or h.other > h.keep + h.small):
        return f'it asked to be alone. Running: {who}; other programs take {h.other:.1f} cores'
    if cores > h.free + 1e-6:
        return f'it needs {cores:.1f} cores and {max(0., h.free):.1f} of {h.cores} are free. Running: {who}; other programs take {h.other:.1f} cores'
    if memory > h.free_memory:
        return f'it needs {memory / GB:.1f} GB and {max(0, h.free_memory) / GB:.1f} GB are free. Running: {who}'


def reserve(run, name, cores, memory, exclusive=False, wait=0., say=None):
    """Writes run/machine.json once the machine fits; Busy after so many seconds of waiting."""
    whole = look(0.)
    if cores > whole.cores - whole.keep or memory > whole.memory - whole.memory_keep:
        raise Busy(f'{name} can never fit: it needs {cores:.1f} cores and {memory / GB:.1f} GB; this computer gives machines at most '
                   f'{whole.cores - whole.keep} cores (PTOLEMY_KEEP_CORES) and {(whole.memory - whole.memory_keep) / GB:.1f} GB')
    end, said = time.monotonic() + wait, False
    while True:
        with _lock():  # one at a time looks and then reserves
            why = _obstacle(look(), cores, memory, exclusive)
            if not why:
                (run / 'machine.json').write_text(json.dumps({'name': name, 'owner': os.getpid(), 'pid': 0, 'cores': cores, 'memory': memory,
                                                              'exclusive': exclusive, 'started': time.time()}))
                return
        if time.monotonic() >= end: raise Busy(f'{name} does not fit: {why}')
        if say and not said: say(f'{name} waits, at most {wait:.0f} s: {why}'); said = True
        time.sleep(min(2., max(.05, end - time.monotonic())))


def note(run, **changes):
    f = run / 'machine.json'; new = run / f'machine.{os.getpid()}'
    new.write_text(json.dumps(json.loads(f.read_text()) | changes)); new.replace(f)


def sweep():
    """Throws away what machines left whose test was killed. Only folders that this library made and nobody asked to keep."""
    for f in RUNS.glob('*/machine.json'):
        try: r = json.loads(f.read_text())
        except (OSError, ValueError): continue
        if not r.get('keep') and not alive(r.get('pid')) and not alive(r.get('owner')): shutil.rmtree(f.parent, ignore_errors=True)


# --- disks ---------------------------------------------------------------------------------------------------------

def clone(source, target):
    """A copy that shares its blocks with the original until one of them changes (APFS): at once, and without room."""
    source, target = pathlib.Path(source).resolve(), pathlib.Path(target)
    for pid, _, command in _processes():
        if re.search(rf' --(?:disk|usb-disk) {re.escape(str(source))}(?: |$)', command):
            raise Error(f'{source} is the disk of a machine that runs ({pid}): a copy made now would be damaged. Shut it down first')
    if _c.clonefile(os.fsencode(source), os.fsencode(target), 0):
        e = ctypes.get_errno()
        if e not in (18, 45): raise OSError(e, os.strerror(e), str(source))  # EXDEV, ENOTSUP: another volume
        subprocess.run(['cp', '-R', source, target], check=True)
    for f in [target, *target.rglob('*')] if target.is_dir() else [target]: f.chmod(f.stat().st_mode | 0o600)
    return target


def new_disk(path, megabytes, name='Test', folder=None):
    """An empty HFS+ disk image with a partition map, or one with a copy of a folder's files."""
    path = pathlib.Path(path)
    if path.exists(): raise FileExistsError(path)
    made = path.with_name(path.name + '.new.dmg')
    c = ['hdiutil', 'create', '-quiet', '-megabytes', str(math.ceil(megabytes)), '-fs', 'HFS+', '-volname', name, '-layout', 'SPUD']
    r = subprocess.run(c + (['-srcfolder', folder, '-format', 'UDRW'] if folder else []) + [made], capture_output=True, text=True)
    if r.returncode: raise Error(f'hdiutil could not make the disk: {r.stderr.strip()}')
    made.rename(path)
    return path
