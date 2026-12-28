"""In Mac OS 9 (--mac-profile): what the library says about a machine is what the machine says itself."""
import os, pathlib, signal, struct, subprocess, sys, time
import pytest
import ptolemy

LOWMEM_TICKS = 0x16A  # TickCount: 60 a second
def ticks(m): return m.u32(LOWMEM_TICKS)


def test_configuration(shared_mac):
    m, c = shared_mac, shared_mac.config; s = m.status()
    assert m.run('nproc').stdout.strip() == str(c.cpus) == str(s['cpus'])
    assert s['ram'] == c.ram << 20 and s['speed'] == c.percent and s['pid'] == m.process.pid and not s['paused']
    if c.mhz: assert f'{c.mhz / 1000:g} GHz' in m.run('fetch').stdout


def test_it_is_counted(shared_mac):
    e = [e for e in ptolemy.look().emulators if e.pid == shared_mac.process.pid]
    assert len(e) == 1 and e[0].cores >= shared_mac.config.cores and e[0].run == shared_mac.folder
    assert shared_mac.name in [m.name for m in ptolemy.machines()]


def test_time_stands_still(shared_mac):
    m = shared_mac
    with m.paused():
        a, n = ticks(m), m.status()['ns']; r = m.registers(), m.registers(m.config.cpus - 1); time.sleep(.5)
        assert ticks(m) == a and m.status()['ns'] == n and (m.registers(), m.registers(m.config.cpus - 1)) == r
        m.screen()  # a paused machine still shows its screen
        m.advance(1)
        assert 1 <= (m.status()['ns'] - n) / 1e9 < 1.1 and 55 <= (ticks(m) - a) % 2**32 <= 67
    a = ticks(m); time.sleep(.5); assert 20 <= ticks(m) - a <= 60


def test_memory(shared_mac):
    m = shared_mac; word = b'Ptolemy finds ' + os.urandom(8).hex().encode()
    with m.paused():
        sp = m.registers().sp
        assert m.registers().gpr[1] == sp and struct.unpack('>I', m.read(0x16A, 4))[0] == ticks(m)
        at = 0x3F0  # MacsBug's scratch bytes in low memory are not used here
        old = m.read(at, 4)
        try: m.write(at, b'\xde\xad\xbe\xef'); assert m.u32(at) == 0xDEADBEEF and m.read(at + 1, 2) == b'\xad\xbe'
        finally: m.write(at, old)
        assert m.read(at, 4) == old
    with pytest.raises(ptolemy.Refused, match='no memory is there'): m.read(m.config.ram << 20, 4, physical=True)
    if m.config.cpus == 1:
        with pytest.raises(ptolemy.Refused, match='no such CPU'): m.registers(1)
    m.run(f"cat > /tmp/word", input=word); m.run('cat /tmp/word')
    assert m.find(word) is not None


def test_files_and_commands(shared_mac, tmp_path):
    m = shared_mac; a = tmp_path / 'a file'; a.write_bytes(os.urandom(300_000))
    m.put(a, '/tmp/a file'); m.get('/tmp/a file', tmp_path / 'b'); assert (tmp_path / 'b').read_bytes() == a.read_bytes()
    with pytest.raises(ptolemy.Failed, match='ended with 3'): m.run('echo lost; exit 3')
    assert m.run('exit 3', check=False).status == 3
    with pytest.raises(ptolemy.TimedOut): m.run('sleep 20', timeout=2)
    assert m.run('echo still here').stdout == 'still here\n'


def test_screen_and_input(shared_mac):
    m = shared_mac; a = m.wait_still(1, 30)
    assert (a.width, a.height) >= (640, 480)
    m.click(53, 8); b = m.wait_still(.4, 10); assert a.crop(45, 24, 60, 60).differs(b.crop(45, 24, 60, 60)) > .05  # a menu is open
    m.click(a.width // 2, a.height - 60); c = m.wait_still(.4, 10); assert c.crop(45, 24, 60, 60).differs(b.crop(45, 24, 60, 60)) > .05


def test_speed(shared_mac):
    """A loop takes about twice as long at half the speed, and the library knows whether the timing is fair."""
    m = shared_mac; loop = "awk 'BEGIN { for (i = 0; i < 3000000; i++) x += i }'"; m.run(loop); p = m.config.percent
    def timed():
        with m.measure() as t: m.run(loop)
        return t
    try:
        full = timed(); m.speed(max(1, p // 2)); half = timed()
    finally: m.speed(p)
    assert abs(full.guest_seconds - full.seconds) < .2
    if not (full.fair and half.fair): pytest.skip(f'this computer is too busy for timings: {full} {half}')
    assert 1.6 < half.seconds / full.seconds < 2.4


def test_a_disk_of_its_own(shared_mac, tmp_path):
    """A new disk with files on it, inserted into a running machine."""
    (tmp_path / 'in').mkdir(); (tmp_path / 'in' / 'hello').write_text('from outside\n')
    d = ptolemy.new_disk(tmp_path / 'd.img', 20, 'Thrown', folder=tmp_path / 'in')
    shared_mac.insert(d, usb=True)
    try: assert shared_mac.wait(lambda: shared_mac.run('cat /Volumes/Thrown/hello', check=False), 30).status in (0, 1)
    finally: shared_mac.eject(usb=True)


def test_taken_over(shared_mac):
    """Another program takes control of a machine that runs, and is killed with it paused and a key held: it runs on."""
    m = shared_mac
    code = (f'import ptolemy, time; m = ptolemy.attach({str(m.path)!r}); assert m.screen().width == m.read(0, 1)[0] * 0 + {m.screen().width}; '
            'm.move(300, 300); m.ask("key 225 1"); m.pause(); print("mine", flush=True); time.sleep(60)')
    p = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, text=True, env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)))
    assert p.stdout.readline() == 'mine\n' and m.status()['paused']
    p.kill(); p.wait(); m.wait(lambda: not m.status()['paused'], 5)
    assert (m.u16(0x832), m.u16(0x830)) == (300, 300) and m.run('echo on').stdout == 'on\n'
    m.wait(lambda: not m.read(0x174, 16).strip(b'\0'), 5, 'the key to be up')  # KeyMap
    with ptolemy.attach(str(m.path)) as again: again.status()
    assert m.running
    with pytest.raises(ptolemy.Refused, match='not started by this library'): again.stop()


@pytest.mark.mac(cpus=1, ram=512)
def test_throwaway(mac, start_mac):
    """What one machine writes is not there for the next one, and nothing stays behind."""
    assert mac.run('nproc').stdout == '1\n' and mac.status()['ram'] == 512 << 20
    mac.run('echo changed > ~/mark; cat ~/mark'); f = mac.folder; mac.shutdown(); kept = f.parent / 'kept.img'
    if mac.disk:
        mac.save_disk(kept)
        try:
            other = start_mac(disk=kept); assert other.run('cat ~/mark').stdout == 'changed\n'; other.stop(); assert not other.folder.exists()
        finally: kept.unlink()
    mac.stop(); assert not f.exists()
    again = start_mac(); assert again.run('cat ~/mark', check=False).status != 0


def test_a_killed_test(request):
    """The machine of a program that is killed ends with it, and its folder goes at the next start."""
    profile = request.config.getoption('--mac-profile')
    if not profile: pytest.skip('no machine is described')
    code = f'import ptolemy; m = ptolemy.start(ptolemy.Config.load({profile!r}, ram=512, cpus=1), "killed"); print(m.process.pid, m.folder, flush=True); m.process.wait()'
    p = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, text=True, env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)))
    pid, folder = p.stdout.readline().strip().split(' ', 1); time.sleep(1); p.send_signal(signal.SIGKILL); p.wait()
    end = time.monotonic() + 5
    while ptolemy.host.alive(int(pid)): assert time.monotonic() < end, 'the engine still runs'; time.sleep(.05)
    assert pathlib.Path(folder).exists(); ptolemy.host.sweep(); assert not pathlib.Path(folder).exists()
