# SPDX-License-Identifier: GPL-2.0-or-later
"""A running machine: its screen, pointer and keys, its memory and registers, commands over SSH, and its end."""
import contextlib, dataclasses, json, os, pathlib, re, shutil, signal, socket, struct, subprocess, tempfile, threading, time, zlib
from . import host

KEYS = {c: 4 + i for i, c in enumerate('abcdefghijklmnopqrstuvwxyz')}
KEYS |= {c: 30 + i for i, c in enumerate('1234567890')}
KEYS |= {'\n': 40, '\t': 43, ' ': 44, '-': 45, '=': 46, '[': 47, ']': 48, '\\': 49, ';': 51, "'": 52, '`': 53, ',': 54, '.': 55, '/': 56}
SHIFTED = dict(zip('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')) | dict(zip('!@#$%^&*()_+{}|:"~<>?', "1234567890-=[]\\;'`,./"))
NAMED = {'return': 40, 'escape': 41, 'delete': 42, 'tab': 43, 'space': 44, 'forward_delete': 76, 'home': 74, 'page_up': 75, 'end': 77,
         'page_down': 78, 'right': 79, 'left': 80, 'down': 81, 'up': 82, 'enter': 88} | {f'f{n}': 57 + n for n in range(1, 13)}
MODIFIERS = {'control': 224, 'shift': 225, 'option': 226, 'command': 227}
ALIASES = {'cmd': 'command', 'ctrl': 'control', 'alt': 'option', 'opt': 'option', 'esc': 'escape', 'backspace': 'delete'}
CHUNK = 65536


class Refused(host.Error):
    """The machine did not take a request."""


class Exited(host.Error):
    """The machine is not running any more."""


class TimedOut(host.Error, TimeoutError):
    """Something did not happen in time."""


class Failed(host.Error):
    """A command in the machine ended with an exit status other than 0."""


@dataclasses.dataclass(frozen=True)
class Result:
    status: int
    stdout: str
    stderr: str

    def __str__(self): return self.stdout


@dataclasses.dataclass(frozen=True)
class Registers:
    pc: int; lr: int; ctr: int; cr: int; xer: int; msr: int; fpscr: int; srr0: int; srr1: int; dar: int; dsisr: int
    gpr: tuple; fpr_bits: tuple; vr: tuple  # numbers, 64-bit numbers, 16 bytes each

    @property
    def fpr(self): return struct.unpack('>32d', struct.pack('>32Q', *self.fpr_bits))

    @property
    def sp(self): return self.gpr[1]


class Screen:
    """One picture: width, height, and rgb, three bytes a pixel from the top left."""
    def __init__(self, width, height, rgb): self.width, self.height, self.rgb = width, height, rgb

    @classmethod
    def ppm(cls, b):
        m = re.match(rb'P6\s+(\d+)\s+(\d+)\s+255\s', b)
        return cls(int(m[1]), int(m[2]), b[m.end():])

    def __eq__(self, other): return isinstance(other, Screen) and (self.width, self.rgb) == (other.width, other.rgb)
    __hash__ = None

    def pixel(self, x, y):
        if not (0 <= x < self.width and 0 <= y < self.height): raise IndexError((x, y))
        i = (y * self.width + x) * 3
        return tuple(self.rgb[i:i + 3])

    def crop(self, x, y, width, height):
        if min(x, y) < 0 or min(width, height) < 1 or x + width > self.width or y + height > self.height: raise IndexError((x, y, width, height))
        return Screen(width, height, b''.join(self.rgb[(r * self.width + x) * 3:(r * self.width + x + width) * 3] for r in range(y, y + height)))

    def differs(self, other):
        """The share of the pixels that are not the same."""
        if (self.width, self.height) != (other.width, other.height): return 1.
        if self.rgb == other.rgb: return 0.
        n = sum(self.rgb[i:i + 3] != other.rgb[i:i + 3] for i in range(0, len(self.rgb), 3))
        return n * 3 / len(self.rgb)

    def png(self):
        w = self.width * 3
        rows = b''.join(b'\0' + self.rgb[y * w:(y + 1) * w] for y in range(self.height))
        chunk = lambda t, x: struct.pack('>I', len(x)) + t + x + struct.pack('>I', zlib.crc32(t + x))
        return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', self.width, self.height, 8, 2, 0, 0, 0))
                + chunk(b'IDAT', zlib.compress(rows, 6)) + chunk(b'IEND', b''))

    def save(self, path): pathlib.Path(path).write_bytes(self.png()); return pathlib.Path(path)


def key_usages(text):
    """The keys of 'command+q', 'return', 'A'."""
    usages = []
    for part in ([text] if len(text) == 1 else text.lower().split('+')):
        part = ALIASES.get(part, part)
        u = MODIFIERS.get(part) or NAMED.get(part) or KEYS.get(part)
        if not u and part in SHIFTED: usages.append(225); u = KEYS[SHIFTED[part]]
        if not u: raise Refused(f'No key {part!r}. Names: {", ".join([*MODIFIERS, *NAMED])}, or a character')
        usages.append(u)
    return usages


class Machine:
    """Operates the machine behind a control socket. ptolemy.start() makes one that is yours and ends with you;
    ptolemy.attach() gives one that runs already."""

    def __init__(self, path, name='machine', ssh_port=None, ssh_config=None, ssh_host='mac', process=None, run=None, note=''):
        self.path, self.name, self.ssh_port, self.ssh_config, self.ssh_host = pathlib.Path(path), name, ssh_port, ssh_config, ssh_host
        self.process, self.folder, self.note = process, run, note
        self.throwaway = False  # its folder goes when it stops
        self.owned = False
        self._sock = self._file = self._size = None
        self._lock = threading.RLock()

    def __repr__(self): return f'<Machine {self.name}{" " + str(self.process.pid) if self.process else ""}>'
    def __enter__(self): return self
    def __exit__(self, *_): self.stop() if self.owned else self.close()

    # --- the socket ---
    def _connect(self):
        s = socket.socket(socket.AF_UNIX); s.settimeout(15)
        try: s.connect(str(self.path))
        except OSError as e: s.close(); raise Refused(f'{self.name} does not answer: {self.note or e}') from None
        self._sock, self._file, self._size = s, s.makefile('rw', encoding='utf-8', newline='\n'), None
        if self.owned: self._say('own')

    def _say(self, line):
        self._file.write(line + '\n'); self._file.flush()
        return self._file.readline()

    def close(self):
        """Lets go of the machine; one that was started here and is owned stops then."""
        with self._lock:
            if self._sock:
                with contextlib.suppress(OSError): self._file.close()
                self._sock.close(); self._sock = self._file = None

    def ask(self, line):
        """One request of the control socket (include/control.h); what follows "ok"."""
        if '\n' in line: raise ValueError('a request is one line')
        with self._lock:
            new = self._file is None
            if new: self._connect()
            try: answer = self._say(line)
            except TimeoutError: self.close(); raise Refused(f'{self.name} did not answer {line.split()[0]!r} in 15 s') from None
            except OSError: answer = ''
            if not answer:
                self.close()
                if self.process and not self.running: raise Exited(self._ended())
                if new: raise Refused(f'{self.name} closed the connection')
                return self._again(line)
        if not answer.startswith('ok'): raise Refused(answer.strip().removeprefix('error '))
        return answer[3:-1]

    def _again(self, line):  # it restarted since the last request
        for _ in range(100):
            try: return self.ask(line)
            except Exited: raise
            except Refused:
                if self._file or not self.process: raise
                time.sleep(.1)
        return self.ask(line)

    # --- its state ---
    @property
    def running(self): return self.process.poll() is None if self.process else self.path.exists()

    def status(self):
        """{'ns': the machine's time, 'paused', 'cpus', 'ram': bytes, 'speed': percent, 'pid'}"""
        return json.loads(self.ask('status'))

    def usage(self):
        """What it has taken of this computer (ptolemy.Usage)."""
        return host.usage(self.process.pid if self.process else self.status()['pid'])

    @contextlib.contextmanager
    def measure(self):
        """What happened in the block: seconds, guest_seconds, cores, waited, and fair: whether its timings can be trusted."""
        m, u, n = Measured(), self.usage(), self.status()['ns']
        yield m
        v = self.usage()
        m.seconds, m.guest_seconds = v.at - u.at, (self.status()['ns'] - n) / 1e9
        m.cores, m.waited = v.since(u)

    def log(self, lines=None):
        """The engine's messages, for a machine that was started here."""
        if not self.folder: raise Refused(f'{self.name} was not started by this library: it has no log here')
        s = (self.folder / 'log.txt').read_text(errors='replace')
        return s if lines is None else '\n'.join(s.splitlines()[-lines:])

    def registers(self, cpu=0):
        r = json.loads(self.ask(f'regs {cpu}'))
        r['gpr'] = tuple(r['gpr']); r['vr'] = tuple(map(bytes.fromhex, r['vr']))
        r['fpr_bits'] = tuple(r.pop('fpr'))  # as bits: a NaN is not equal to itself
        return Registers(**r)

    # --- its time ---
    def pause(self):
        """Stops its time. It runs on when this connection closes."""
        self.ask('pause')
        self.wait(lambda: self.status()['paused'], 5, 'the machine to pause', every=.002)

    def resume(self): self.ask('resume')

    @contextlib.contextmanager
    def paused(self):
        self.pause()
        try: yield self
        finally: self.resume()

    def advance(self, seconds):
        """Lets a paused machine run for so much of its own time, and pauses it."""
        ms = round(seconds * 1000)
        if not 1 <= ms < 10**9: raise ValueError('from 0.001 s to 999999 s')
        self.ask(f'run {ms}')
        self.wait(lambda: self.status()['paused'], seconds * 4 + 10, f'{seconds} s of its time', every=.002)

    def speed(self, percent):
        """The CPUs' share of this computer's speed, 1 to 100 (ptolemy.percent_of(1250) for 1.25 GHz)."""
        self.ask(f'speed {percent}')

    # --- its memory ---
    def _space(self, address, size, physical):
        if size < 0 or address < 0 or address + size > 1 << 32: raise ValueError(f'{address:#x} and {size} bytes are not in 32 bits')
        return 'p' if physical else 'v'

    def read(self, address, size, physical=False):
        """Bytes, as the running program sees memory; physical: of the RAM. At most 65536 are of one moment, unless it is paused."""
        w = self._space(address, size, physical)
        return b''.join(bytes.fromhex(self.ask(f'read {w} {address + i:x} {min(CHUNK, size - i)}')) for i in range(0, size, CHUNK))

    def write(self, address, data, physical=False):
        data = bytes(data); w = self._space(address, len(data), physical)
        for i in range(0, len(data), CHUNK): self.ask(f'write {w} {address + i:x} {data[i:i + CHUNK].hex()}')

    def u8(self, address, physical=False): return self.read(address, 1, physical)[0]
    def u16(self, address, physical=False): return int.from_bytes(self.read(address, 2, physical))
    def u32(self, address, physical=False): return int.from_bytes(self.read(address, 4, physical))

    def find(self, what, start=0, end=None, physical=True):
        """The first address that holds these bytes, or None. In all of its RAM unless told where."""
        if not what: raise ValueError('nothing to look for')
        end = end if end is not None else self.status()['ram'] if physical else 1 << 32
        at, tail = start, b''
        while at < end:
            n = min(CHUNK, end - at); b = tail + self.read(at, n, physical)
            if (i := b.find(what)) >= 0: return at - len(tail) + i
            tail = b[-(len(what) - 1):] if len(what) > 1 else b''; at += n

    # --- its screen, pointer and keys ---
    def screen(self):
        d = pathlib.Path(tempfile.mkdtemp(prefix='ptolemy-'))
        try:
            self.ask(f'shot {d}')
            try: s = Screen.ppm((d / 'shot-0000.ppm').read_bytes())
            except FileNotFoundError: raise Refused(f'{self.name} shows no picture yet') from None
        finally: shutil.rmtree(d, ignore_errors=True)
        self._size = s.width, s.height
        return s

    def move(self, x, y, button=0):
        """The pointer to a pixel of the screen; returns when the Mac has it there, and the button too."""
        if not self._size: self.screen()
        w, h = self._size
        if not (0 <= x < w and 0 <= y < h): raise Refused(f'({x}, {y}) is outside the screen of {w} x {h}')
        at = lambda v, n: (v * 32768 + n - 1) // n  # the engine's x * n / 32768 is v again
        end = time.monotonic() + 3
        while True:
            self.ask(f'abs {at(x, w)} {at(y, h)} {button}')
            try: self.ask('settle'); return
            except Refused as e:
                if 'did not arrive' not in str(e): raise
                if time.monotonic() > end: raise Refused(f'The pointer does not follow: {self.name} hides its cursor, or has not started yet') from None
                time.sleep(.1)

    def click(self, x, y, count=1, modifiers=()):
        held = [MODIFIERS[ALIASES.get(k, k)] for k in modifiers]
        try:
            self.move(x, y)
            for u in held: self.ask(f'key {u} 1'); self.ask('settle')
            for _ in range(count):
                self.move(x, y, 1); time.sleep(.04); self.move(x, y); time.sleep(.04)
        finally:
            for u in held: self.ask(f'key {u} 0')

    def drag(self, x, y, to_x, to_y):
        self.move(to_x, to_y); self.move(x, y)  # both are on the screen
        try:
            self.move(x, y, 1); time.sleep(.2)  # the program begins to follow the pointer
            for i in range(1, 5): self.move(x + (to_x - x) * i // 4, y + (to_y - y) * i // 4, 1)
            time.sleep(.1)
        finally: self.move(to_x, to_y)

    def _press(self, usages, hold=.02):
        try:
            for down, order in (1, usages), (0, usages[::-1]):
                for u in order: self.ask(f'key {u} {down}'); self.ask('settle'); time.sleep(hold)
        except BaseException:
            with contextlib.suppress(host.Error): self.ask('release')
            raise

    def key(self, keys, count=1):
        """Keys together: 'command+q', 'return', 'shift+tab'."""
        usages = key_usages(keys)
        for _ in range(count): self._press(usages)

    def type(self, text):
        """Text as on a US keyboard; a line break is Return."""
        text = text.replace('\r\n', '\n').replace('\r', '\n')
        if bad := sorted({c for c in text if c not in KEYS and c not in SHIFTED}):
            raise Refused(f'Not on the US keyboard: {" ".join(bad)}. Nothing was typed')
        for c in text: self._press([225, KEYS[SHIFTED[c]]] if c in SHIFTED else [KEYS[c]], .004)

    # --- waiting ---
    def wait(self, condition, timeout=60, what='the condition', every=.1):
        """Calls condition until it gives something true, and returns that."""
        end = time.monotonic() + timeout
        try: before = self.usage()
        except (host.Error, OSError): before = None
        while True:
            if v := condition(): return v
            if self.process and not self.running: raise Exited(self._ended())
            if time.monotonic() > end:
                late = f'Waited {timeout:.0f} s for {what}'
                with contextlib.suppress(host.Error, OSError):
                    waited = self.usage().since(before)[1] if before else 0
                    if waited > .2: late += f'. This computer is overloaded: the machine waited for a core {waited:.0%} of its working time'
                raise TimedOut(late)
            time.sleep(every)

    def wait_still(self, seconds=1., timeout=60, ignore=.002):
        """Waits until the screen has not changed for so long, but for this share of it (a clock, a cursor); the picture."""
        last, since = self.screen(), time.monotonic()
        def still():
            nonlocal last, since
            now = self.screen()
            if now.differs(last) > ignore: last, since = now, time.monotonic()
            return time.monotonic() - since >= seconds
        self.wait(still, timeout, f'the screen to be still for {seconds} s', every=.2)
        return last

    # --- SSH ---
    def _ssh(self, program, *arguments):
        if not self.ssh_port: raise Refused(f'{self.name} has no SSH port')
        if not self.ssh_config: raise Refused(f'No ssh_config is given for {self.name}: it names the user and the key')
        return [program, '-F', str(self.ssh_config), '-o', 'ProxyCommand=none', '-o', 'HostName=127.0.0.1', '-o', f'Port={self.ssh_port}',
                '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', *arguments]

    def run(self, command, timeout=60, check=True, input=None):
        """A command in the machine's shell. check: Failed when its exit status is not 0."""
        try:
            r = subprocess.run(self._ssh('ssh', self.ssh_host, command), capture_output=True, timeout=timeout,
                               **({'input': input.encode() if isinstance(input, str) else input} if input is not None else {'stdin': subprocess.DEVNULL}))
        except subprocess.TimeoutExpired as e:
            raise TimedOut(f'{command!r} was not done after {timeout} s; it was cut off\n{(e.stdout or b"").decode("utf-8", "replace")}') from None
        r = Result(r.returncode, r.stdout.decode('utf-8', 'replace'), r.stderr.decode('utf-8', 'replace'))
        if check and r.status: raise Failed(f'{command!r} ended with {r.status}\n{r.stdout[-4000:]}{r.stderr[-4000:]}')
        return r

    def wait_ssh(self, timeout=180):
        """Waits until its SSH server answers."""
        self.wait(lambda: self.run('true', 20, check=False).status == 0, timeout, 'its SSH server', every=.5)
        return self

    def _copy(self, line, timeout):
        r = subprocess.run(self._ssh('sftp', '-q', '-b', '-', self.ssh_host), input=line.encode(), capture_output=True, timeout=timeout)
        if r.returncode: raise Failed(f'{line.strip()}: {r.stderr.decode("utf-8", "replace").strip()}')

    def put(self, source, target, timeout=600): self._copy(f'put {_quoted(source)} {_quoted(target)}\n', timeout)
    def get(self, source, target, timeout=600): self._copy(f'get {_quoted(source)} {_quoted(target)}\n', timeout)

    # --- its disks ---
    def insert(self, path, usb=False):
        """A CD image, or with usb a disk image. The Mac writes to a disk: give it a copy (ptolemy.clone)."""
        path = pathlib.Path(path).resolve(strict=True)
        if '\n' in str(path): raise ValueError('a path is one line')
        self.ask(f'media {int(usb)} {path}')

    def eject(self, usb=False): self.ask(f'media {int(usb)} -')

    def save_disk(self, path):
        """Keeps the disk of a machine that has shut down, for others to start from."""
        if not self.folder or not self.disk: raise Refused(f'{self.name} has no disk of its own')
        if self.running: raise Refused(f'{self.name} still runs: shut it down first')
        return host.clone(self.disk, path)

    disk = None

    # --- its end ---
    def _ended(self):
        code = self.process.poll()
        try: tail = '\n' + self.log(8)
        except (host.Error, OSError): tail = ''
        return f'{self.name} is not running any more (exit {code}){tail}'

    def shutdown(self, timeout=60):
        """Shuts Mac OS down over SSH, so that its disks are whole; waits until the machine is off."""
        self.run('shutdown', 30, check=False)
        self.join(timeout)

    def join(self, timeout=60):
        """Waits until the machine is off."""
        end = time.monotonic() + timeout
        while self.running:
            if time.monotonic() > end: raise TimedOut(f'{self.name} still runs after {timeout} s')
            time.sleep(.05)

    def stop(self):
        """Ends it at once, as when its power goes, and throws its disks away if they are a test's."""
        if not self.owned and not self.folder: raise Refused(f'{self.name} was not started by this library: shut it down yourself')
        p = self.process
        if not p: self.ask('quit')  # another program started it
        elif p.poll() is None:
            with contextlib.suppress(host.Error): self.ask('quit')
            for how in (None, signal.SIGTERM, signal.SIGKILL):
                if how: p.send_signal(how)
                try: p.wait(5); break
                except subprocess.TimeoutExpired: pass
        self.close()
        if self.throwaway and self.folder: shutil.rmtree(self.folder, ignore_errors=True)


class Measured:
    seconds = guest_seconds = cores = waited = 0.

    @property
    def fair(self):
        """It hardly ever waited for a core: the machine was as fast as it is alone."""
        return self.waited < .05

    def __repr__(self): return f'<{self.seconds:.2f} s, {self.cores:.2f} cores, waited for a core {self.waited:.1%}>'


def _quoted(path): return '"' + str(path).replace('\\', '\\\\').replace('"', '\\"') + '"'
