# SPDX-License-Identifier: GPL-2.0-or-later
"""Starts machines from a description, and finds those that run."""
import atexit, dataclasses, functools, json, os, pathlib, re, shutil, socket, subprocess, sys, tempfile, time, tomllib
from . import host
from .machine import Exited, Machine, Refused

APP = pathlib.Path('/Applications/Ptolemy.app/Contents/Resources')
INSTALLED = host.HOME / 'Library/Application Support/Ptolemy/Installations'
SOCKETS = host.HOME / '.ptolemy-agent'
COMPATIBLE = ('" /" find-device " PowerMac3,1" encode-string " MacRISC" encode-string encode+ " MacRISC2" encode-string encode+ '
              '" Power Macintosh" encode-string encode+ " compatible" property device-end ')  # what the app gives Mac OS 9


@functools.cache
def host_mhz():
    """About which G4 a machine is like at full speed on this computer: the app's numbers (InstallCore.swift, hostG4MHz)."""
    chip = subprocess.run(['sysctl', '-n', 'machdep.cpu.brand_string'], capture_output=True, text=True).stdout
    return next((mhz for name, mhz in (('M1', 3150), ('M2', 3200), ('M3', 4050), ('M4', 5000), ('M5', 5550)) if f'Apple {name}' in chip), 5000)


def percent_of(mhz): return max(1, min(100, round(mhz * 100 / host_mhz())))


@dataclasses.dataclass(frozen=True)
class Config:
    """A machine for Mac OS 9. disk and cd are copied before the machine sees them (copy=False: it writes to that disk itself)."""
    disk: str | os.PathLike | None = None
    cd: str | os.PathLike | None = None
    boot: str = ''  # 'cd', 'hd:4' (a partition of the disk), or Open Firmware's words; '': the CD if there is one
    cpus: int = 2
    cpu: str = '7455'  # 750, 7400, 7447a, 7455
    mhz: int | None = 1250  # None: as fast as this computer can
    ram: int = 1536  # MB
    vram: int = 64
    ssh: bool = True  # a free port of this computer leads to the machine's port 22
    ssh_config: str | os.PathLike | None = None
    ssh_host: str = 'mac'
    network: bool = True
    sound: bool = False
    window: bool = False
    copy: bool = True
    exclusive: bool = False  # for measurements: no other emulator runs beside it
    limit: int = 3600  # seconds until it is stopped, whatever happens; 0: none
    arguments: tuple = ()  # more of the engine's
    environment: dict = dataclasses.field(default_factory=dict)

    def __post_init__(self):
        for f, ok, what in (('cpus', self.cpus in (1, 2), '1 or 2'), ('ram', 512 <= self.ram <= 2048 and not self.ram % 64, '512 to 2048 MB, a multiple of 64'),
                            ('mhz', self.mhz is None or 100 <= self.mhz, 'at least 100, or None for full speed'),
                            ('cpu', self.cpu in ('750', '7400', '7447a', '7455'), '750, 7400, 7447a or 7455')):
            if not ok: raise ValueError(f'{f} is {what}, not {getattr(self, f)!r}')
        if not self.disk and not self.cd: raise ValueError('a machine needs a disk or a cd to start from')

    @classmethod
    def load(cls, path, **changes):
        """From a TOML file with these names; its paths are relative to the file. mhz = 0: full speed."""
        path = pathlib.Path(path).expanduser()
        d = tomllib.loads(path.read_text())
        if unknown := set(d) - {f.name for f in dataclasses.fields(cls)}: raise ValueError(f'{path}: no such setting: {", ".join(sorted(unknown))}')
        for k in ('disk', 'cd', 'ssh_config'):
            if d.get(k): d[k] = path.parent / pathlib.Path(d[k]).expanduser()
        if d.get('mhz') == 0: d['mhz'] = None
        if 'arguments' in d: d['arguments'] = tuple(d['arguments'])
        return cls(**d | changes)

    @property
    def percent(self): return percent_of(self.mhz) if self.mhz else 100
    @property
    def cores(self): return round(self.cpus * self.percent / 100 + .2, 2)  # .2: its disks, screen and sound
    @property
    def memory(self): return (self.ram + self.vram) * host.MB + host.OVERHEAD


def _file(variable, *places):
    if v := os.environ.get(variable): places = (v,)
    for p in map(pathlib.Path, places):
        if p.exists(): return p
    raise host.Error(f'{places[0]} is not there; name the file in {variable}')


def _port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def _say(text): print(f'ptolemy: {text}', file=sys.stderr, flush=True)


def start(config=None, name='test', wait=600, keep=False, **changes):
    """Starts a machine on copies of its disks and returns it, a few milliseconds later: wait_ssh() waits for Mac OS.

    It waits up to wait seconds for room beside the other emulators (Busy after that). The machine and its copies go when
    it is stopped, at the end of a with, and when this program ends in any way. keep=True: it stays and so do its disks."""
    config = dataclasses.replace(config, **changes) if config else Config(**changes)
    engine = _file('PTOLEMY_ENGINE', APP / 'Ptolemy Engine'); firmware = _file('PTOLEMY_FIRMWARE', APP / 'openbios-ppc-v5')
    for f in (config.disk, config.cd, config.ssh_config):
        if f and not pathlib.Path(f).exists(): raise FileNotFoundError(f)
    host.sweep(); host.RUNS.mkdir(parents=True, exist_ok=True)
    run = pathlib.Path(tempfile.mkdtemp(prefix=re.sub(r'[^A-Za-z0-9._]+', '-', name)[:24] + '-', dir=host.RUNS))
    m = None
    try:
        host.reserve(run, name, config.cores, config.memory, config.exclusive, wait, _say)
        if keep: host.note(run, keep=True)
        c = [engine, '--rom', firmware, '--radeon-fast', '--ram-mb', config.ram, '--nvram', run / 'nvram.bin', '--of', 'auto-boot?=true',
             '--cpu', config.cpu, '--vram-mb', config.vram, '--radeon-id', '4966', '--seconds', 0 if keep else config.limit]
        disk = None
        if config.cd: c += ['--cd', host.clone(config.cd, run / 'cd.iso')]
        if config.disk:
            source = pathlib.Path(config.disk)
            disk = host.clone(source, run / ('disk' + source.suffix)) if config.copy else source.resolve()
            c += ['--disk', disk]
        boot = config.boot or ('cd' if config.cd else 'hd:4')
        if boot == 'cd' or re.fullmatch(r'hd:\d+', boot): boot = f'boot {boot if boot != "cd" else "cd:"},\\\\:tbxi'
        c += ['--of', f'boot-command={COMPATIBLE}{boot}']
        e = dict(os.environ, HOME=str(run), PT_CPUS=str(config.cpus), PT_DISPLAY_NDRV='classic', PT_CONTROL=str(run / 'control'))
        if config.mhz: e |= {'PT_CPU_SPEED': str(config.percent), 'PT_CPU_MHZ': str(config.mhz)}
        port = None
        if config.network:
            c += ['--network-user', '--network-gmac']
            if config.ssh: port = _port(); e['PT_NET_FORWARD'] = f'{port}:22'
        if config.sound: c.append('--audio')
        if config.window: c.append('--window')
        with open(run / 'log.txt', 'wb') as log:
            p = subprocess.Popen([str(x) for x in (*c, *config.arguments)], env=e | config.environment, stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        m = Machine(run / 'control', name, port, config.ssh_config, config.ssh_host, p, run)
        m.disk, m.config, m.throwaway = disk, config, not keep
        host.note(run, pid=p.pid, control=str(run / 'control'), port=port, ssh_config=str(config.ssh_config or ''), ssh_host=config.ssh_host)
        end = time.monotonic() + 20
        while True:  # its socket is there before the Mac's first instruction
            if not m.running: raise Exited(m._ended())
            try: m.ask('hello' if keep else 'own'); break
            except Refused:
                if time.monotonic() > end: raise
                time.sleep(.01)
        m.owned = not keep
    except BaseException:
        if m: m.throwaway = True; m.stop()
        shutil.rmtree(run, ignore_errors=True)
        raise
    if not keep: atexit.register(m.stop)
    return m


def installed():
    """The app's machines: name -> (its folder, its installation.json)."""
    found = {}
    for f in sorted(INSTALLED.glob('*.ptolemy/installation.json')):
        try: i = json.loads(f.read_text())
        except (OSError, ValueError): continue
        found[i.get('name', f.parent.stem)] = f.parent, i
    return found


def machines(ssh_config=None, ssh_host='mac', ssh_port=None):
    """Machines that can be operated or could be: this library's that run, and the app's."""
    found = []
    for f, r in host._reservations():
        if r.get('pid') and r.get('control'):
            found.append(Machine(r['control'], r['name'], r.get('port'), r.get('ssh_config') or None, r.get('ssh_host', 'mac'), run=f))
    for name, (folder, i) in installed().items():
        path = SOCKETS / f'{folder.stem[:8].lower()}.control'
        note = 'turn on "Allow automation" in its settings and start it again' if i.get('automation') is False else ''
        found.append(Machine(path, name, ssh_port or i.get('sshPort'), ssh_config, ssh_host,
                             note=note or ('' if path.exists() else 'it is not running, or an older Ptolemy started it')))
    return found


def attach(name=None, ssh_config=None, ssh_host='mac'):
    """Takes control of a machine that runs, by its name or its control socket; without either the only one. It runs on
    afterwards, with no key or button held and not paused, whoever started it."""
    if name and '/' in str(name): return Machine(name, ssh_config=ssh_config, ssh_host=ssh_host)
    here = [m for m in machines(ssh_config, ssh_host) if (m.name == name if name else m.path.exists())]
    if len(here) == 1: return here[0]
    raise Refused(f'{"No" if not here else "More than one"} machine{f" is named {name}" if name else " runs"}; there are: '
                  + (', '.join(m.name for m in machines()) or 'none'))
