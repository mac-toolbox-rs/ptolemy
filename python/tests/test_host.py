"""Without an emulator: reservations, disks, settings, the client's side of the control socket."""
import json, os, pathlib, socket, struct, subprocess, sys, tempfile, threading, time, types
import pytest
import ptolemy
from ptolemy import host, launch
from ptolemy.machine import Machine, Screen, key_usages


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(host, 'STATE', tmp_path); monkeypatch.setattr(host, 'RUNS', tmp_path / 'run')
    return tmp_path


def fake(monkeypatch, *emulators, other=0., free=20):
    monkeypatch.setattr(host, 'look', lambda sample=0: host.Host(8, 4, 2, 32 * host.GB, free * host.GB, 4 * host.GB, other, emulators))


def emulator(cores, memory=0, come=0, exclusive=False): return host.Emulator(1, 'other', cores, 0, 0, memory, come, None, exclusive)


def folder(state, name):
    f = state / 'run' / name; f.mkdir(parents=True); return f


@pytest.mark.parametrize('running, cores, memory, exclusive, says', [
    ((), 2.2, 2, False, None),
    ((4.,), 2.2, 2, False, 'needs 2.2 cores and 2.0 of 8 are free'),
    ((4.,), 2., 2, False, None),
    ((), 1., 17, False, 'needs 17.0 GB and 16.0 GB are free'),
    ((.1,), 1., 1, True, 'asked to be alone'),
    ((), 1., 1, True, None)])
def test_fits(state, monkeypatch, running, cores, memory, exclusive, says):
    fake(monkeypatch, *map(emulator, running)); f = folder(state, 'a')
    if not says: host.reserve(f, 'a', cores, memory * host.GB, exclusive); assert (f / 'machine.json').exists(); return
    with pytest.raises(ptolemy.Busy, match=says): host.reserve(f, 'a', cores, memory * host.GB, exclusive)
    assert not (f / 'machine.json').exists()


def test_other_limits(state, monkeypatch):
    f = folder(state, 'a')
    fake(monkeypatch, emulator(.1, exclusive=True))
    with pytest.raises(ptolemy.Busy, match='asked to be alone'): host.reserve(f, 'a', 1, 1)
    fake(monkeypatch, emulator(1, come=10 * host.GB))  # memory that it was promised and has not touched
    with pytest.raises(ptolemy.Busy, match='6.0 GB are free'): host.reserve(f, 'a', 1, 7 * host.GB)
    fake(monkeypatch, other=10.)  # a build on every core
    with pytest.raises(ptolemy.Busy, match='other programs take 10.0'): host.reserve(f, 'a', 2.5, 1)
    fake(monkeypatch)
    with pytest.raises(ptolemy.Busy, match='can never fit'): host.reserve(f, 'a', 7, 1, wait=1000)


def test_waits_for_room(state, monkeypatch):
    end = time.monotonic() + .4; big, none = emulator(6), ()
    monkeypatch.setattr(host, 'look', lambda sample=0: host.Host(8, 4, 2, 32 * host.GB, 20 * host.GB, 4 * host.GB, 0., (big,) if time.monotonic() < end else none))
    said = []; host.reserve(folder(state, 'a'), 'a', 1, 1, wait=10, say=said.append)
    assert time.monotonic() >= end and len(said) == 1


def test_at_once(state):
    """Eight programs want 1.5 cores each at the same moment: never more are let in than fit."""
    code = ('''
import dataclasses, sys
from ptolemy import host
real = host.look
def look(sample=0):  # only the reservations: not what this computer does besides
    h = real(.01); return dataclasses.replace(h, cores=8, keep=2, memory_free=h.memory, other=0., emulators=tuple(e for e in h.emulators if e.run))
host.look = look
f = host.RUNS / sys.argv[1]; f.mkdir(parents=True)
try: host.reserve(f, sys.argv[1], 1.5, 1); print('in', flush=True)
except host.Busy: print('out', flush=True)
sys.stdin.read()''')
    env = dict(os.environ, PTOLEMY_STATE=str(state), PYTHONPATH=os.pathsep.join(sys.path))
    p = [subprocess.Popen([sys.executable, '-c', code, str(i)], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) for i in range(8)]
    said = [q.stdout.readline().strip() for q in p]
    for q in p: q.stdin.close(); q.wait()
    assert sorted(said) == ['in'] * 4 + ['out'] * 4


def test_sweep(state):
    gone = subprocess.Popen(['true']); gone.wait()
    for name, r in {'dead': {'pid': 0, 'owner': gone.pid}, 'mine': {'pid': 0, 'owner': os.getpid()}, 'runs': {'pid': os.getpid(), 'owner': gone.pid},
                    'kept': {'pid': 0, 'owner': gone.pid, 'keep': True}}.items(): (folder(state, name) / 'machine.json').write_text(json.dumps(r))
    folder(state, 'not ours')
    host.sweep()
    assert {f.name for f in (state / 'run').iterdir()} == {'mine', 'runs', 'kept', 'not ours'}


def test_usage():
    """A process that computes is seen to, and one that sleeps has not waited."""
    a = host.usage(os.getpid()); end = time.monotonic() + .3
    while time.monotonic() < end: pass
    cores, waited = host.usage(os.getpid()).since(a)
    assert .5 < cores < 1.3 and 0 <= waited < 1
    b = host.usage(os.getpid()); time.sleep(.2); assert host.usage(os.getpid()).since(b)[0] < .2


def test_disks(tmp_path):
    a = ptolemy.new_disk(tmp_path / 'a.img', 20, 'Work', folder=pathlib.Path(__file__).parent)
    assert a.read_bytes()[:2] == b'ER' and b'test_host.py'.decode().encode('utf-16-be') in a.read_bytes()
    with pytest.raises(FileExistsError): ptolemy.new_disk(a, 20)
    a.chmod(0o400); before = a.read_bytes(); b = ptolemy.clone(a, tmp_path / 'b.img')
    with open(b, 'r+b') as f: f.write(b'changed')
    assert a.read_bytes() == before and b.read_bytes()[7:] == before[7:]
    p = subprocess.Popen(['bash', '-c', 'exec -a "$0" sleep 20', f'ptolemy-engine --disk {a}'])
    try:
        time.sleep(.3)
        with pytest.raises(ptolemy.Error, match='a machine that runs'): ptolemy.clone(a, tmp_path / 'c.img')
    finally: p.kill(); p.wait()


def test_config(tmp_path):
    f = tmp_path / 'm.toml'; f.write_text('disk = "d.img"\nmhz = 0\ncpus = 1\nssh_config = "/x/config"\n')
    c = ptolemy.Config.load(f, ram=512)
    assert (c.disk, c.mhz, c.percent, c.cpus, c.ram, str(c.ssh_config), c.cores) == (tmp_path / 'd.img', None, 100, 1, 512, '/x/config', 1.2)
    f.write_text('disc = "d.img"\n')
    with pytest.raises(ValueError, match='no such setting: disc'): ptolemy.Config.load(f)
    for bad in {'cpus': 3}, {'ram': 4096}, {'ram': 256}, {'mhz': 0}, {'cpu': 'G5'}, {'disk': None}:
        with pytest.raises(ValueError): ptolemy.Config(**{'disk': 'x'} | bad)


def test_engine_that_ends(state, tmp_path, monkeypatch):
    """Its last words are in the exception, and nothing stays behind."""
    fake(monkeypatch); (tmp_path / 'd.img').write_bytes(b'x' * 512); e = tmp_path / 'ptolemy-engine'
    e.write_text('#!/bin/sh\necho no such ROM\nexit 3\n'); e.chmod(0o755)
    monkeypatch.setenv('PTOLEMY_ENGINE', str(e)); monkeypatch.setenv('PTOLEMY_FIRMWARE', str(e))
    with pytest.raises(ptolemy.Exited, match=r'(?s)exit 3.*no such ROM'): ptolemy.start(disk=tmp_path / 'd.img')
    assert not list((tmp_path / 'run').iterdir())


@pytest.fixture
def server():
    """A control socket that answers from a table and keeps what it was asked."""
    d = tempfile.TemporaryDirectory(dir='/tmp'); l = socket.socket(socket.AF_UNIX); l.bind(d.name + '/c'); l.listen()
    s = types.SimpleNamespace(asked=[], answers={}, path=d.name + '/c')
    def serve():
        while True:
            try: c, _ = l.accept()
            except OSError: return
            with c, c.makefile('rw') as f:
                for line in f:
                    line = line.strip(); s.asked.append(line); a = s.answers.get(line.split()[0], 'ok')
                    f.write((a(line) if callable(a) else a) + '\n'); f.flush()
    threading.Thread(target=serve, daemon=True).start()
    yield s
    l.close(); d.cleanup()


def test_memory(server):
    ram = bytearray(200_000); ram[65530:65540] = b'0123456789'
    server.answers['status'] = 'ok ' + json.dumps({'ram': len(ram), 'paused': False, 'ns': 1, 'pid': os.getpid()})
    server.answers['read'] = lambda q: 'ok ' + ram[(a := int(q.split()[2], 16)):a + int(q.split()[3])].hex()
    m = Machine(server.path)
    assert m.read(65530, 10) == b'0123456789' and len(m.read(0, 150_000)) == 150_000 and m.u32(65530) == 0x30313233
    assert m.find(b'0123456789') == 65530 and m.find(b'nowhere') is None and m.find(b'9', 65536) == 65539
    m.write(16, b'\x00\xff'); assert server.asked[-1] == 'write v 10 00ff'
    for bad in (-1, 4), (0xffffffff, 2), (0, -1):
        with pytest.raises(ValueError): m.read(*bad)
    server.answers['read'] = 'error no memory is there'
    with pytest.raises(ptolemy.Refused, match='^no memory is there$'): m.read(0, 4)


def test_registers(server):
    r = {n: i for i, n in enumerate('pc lr ctr cr xer msr fpscr srr0 srr1 dar dsisr'.split())}
    r |= {'gpr': list(range(32)), 'fpr': [struct.unpack('>Q', struct.pack('>d', 1.5))[0]] * 32, 'vr': ['00' * 15 + 'ff'] * 32}
    server.answers['regs'] = 'ok ' + json.dumps(r); g = Machine(server.path).registers()
    assert g.sp == 1 and g.fpr[31] == 1.5 and g.vr[0][15] == 255 and g.dsisr == 10


def test_times_out(server):
    server.answers['status'] = 'ok ' + json.dumps({'pid': os.getpid()}); m = Machine(server.path)
    with pytest.raises(ptolemy.TimedOut, match='Waited 0 s for tea'): m.wait(lambda: False, .1, 'tea')
    server.answers['key'] = 'error no'
    with pytest.raises(ptolemy.Refused): m.key('command+q')
    assert server.asked[-1] == 'release'


def test_screen_and_keys():
    a = Screen(2, 2, bytes(range(12))); b = Screen(2, 2, bytes(range(11)) + b'x')
    assert a.pixel(1, 1) == (9, 10, 11) and a.crop(1, 0, 1, 2).rgb == bytes([3, 4, 5, 9, 10, 11]) and a.differs(b) == .25 and a != b
    assert Screen.ppm(b'P6\n2 2\n255\n' + a.rgb) == a and a.png()[:4] == b'\x89PNG'
    assert key_usages('command+Q') == [227, 20] and key_usages('A') == [225, 4] and key_usages('+') == [225, 46]
    with pytest.raises(ptolemy.Refused): key_usages('hyper+x')
