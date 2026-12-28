# Ptolemy from Python

Starts Macs, operates them, looks into them and throws them away: for tests of software for Mac OS 9, and for scripts.
Plain Python 3.11 or newer, no packages; the tests use pytest.

```python
import ptolemy

mac_config = ptolemy.Config(disk='base.img', ssh_config='ssh/config', cpus=2, mhz=1250, ram=1536)
with ptolemy.start(mac_config) as mac:          # on a copy of the disk, which goes afterwards
    mac.wait_ssh()
    mac.put('hello.c', '/tmp/hello.c')
    assert mac.run('cd /tmp; cc hello.c -o hello; ./hello').stdout == 'Hello\n'
    mac.click(53, 8); mac.wait_still().save('file-menu.png')
```

Use it with `PYTHONPATH=.../python`, or install it with `pip install -e python`.

## Machines

`Config` has `disk`, `cd`, `cpus` (1, 2), `mhz` (None: full speed), `ram` (512 to 2048 MB), `ssh_config`, `network`, `window` and
more; `Config.load('dual.toml')` reads the same names from a file, with paths relative to it:

```toml
cd = "cd.img"
disk = "work.img"
ssh_config = "ssh/config"     # the user and the key; its Host is ssh_host, "mac" unless set
cpus = 2
mhz = 1250                    # 0: as fast as this computer can
ram = 1536
```

- `start()` clones the disks (APFS: at once, and without room until something changes), finds a free port for SSH and returns.
  The machine ends with the `with`, with the program, and also when the program is killed. `keep=True` leaves it running.
- `mac.shutdown()` and then `mac.save_disk('new-base.img')` keep a disk that was set up, for others to start from.
- `new_disk(path, megabytes, name, folder)` makes an HFS+ image with files on it; `mac.insert(path, usb=True)` puts it into a
  running Mac.
- `attach('Mac OS 9')` takes control of a machine that runs already: the app's, or one that another program started. It runs on
  when you are done, with nothing held down and not paused. The person at its window can use it at the same time, so the pointer
  is shared. "Allow automation" in a machine's settings, on unless you turn it off, decides at its start whether this works.

## What a machine can do

| | |
|---|---|
| Commands | `run(command)`, `put`, `get`, `wait_ssh`, `shutdown` |
| Screen | `screen()` with `pixel`, `crop`, `differs`, `save`; `wait_still()` |
| Input | `click`, `drag`, `move`, `type`, `key('command+q')`: they return when the Mac has taken it |
| Time | `pause`, `resume`, `with mac.paused():`, `advance(0.5)`, `speed(percent)` |
| Memory | `read`, `write`, `u8`, `u16`, `u32`, `find(bytes)`, by the program's addresses or `physical=True` |
| CPUs | `registers(cpu)`: `pc`, `lr`, `gpr`, `fpr`, `vr`, ... |
| State | `status()`, `usage()`, `log()`, `wait(condition, timeout)` |

There are no breakpoints. An address that no program used lately can be refused, as the nanokernel maps pages when they are used.

## Many at a time

A machine reserves its cores and memory before it starts. Every emulator on this computer counts, also QEMU, Snow and what
other programs started; two performance cores (`PTOLEMY_KEEP_CORES`) and an eighth of the memory stay free. A machine that does
not fit waits (`wait=600` seconds) and is refused then (`Busy`, with what runs). `exclusive=True` waits until it is alone.

```sh
python3 -m ptolemy ps       # what runs, what it takes, how long it waited for a core, what is free; top: again and again
```

`with mac.measure() as m:` tells whether a timing counts: `m.waited` is the share of its working time that the machine waited
for a core, `m.fair` that it hardly did. A machine with `mhz` holds that speed on a busy computer much longer than one without.

## pytest

```python
def test_two_cpus(mac):                    # a machine of its own, on fresh copies of the disks
    assert mac.run('nproc').stdout == '2\n'

@pytest.mark.mac(cpus=1, ram=512)
def test_small(mac): ...
```

`PTOLEMY_PROFILE=dual.toml PYTHONPATH=python pytest -p ptolemy.pytest_plugin` (without `-p` once it is installed). `shared_mac` is one
machine for all tests that take it, `start_mac(cpus=1)` starts more. What a failed test leaves (screen, registers, log) goes to
`mac-artifacts`. Without a profile the tests are skipped.

The library's own tests: `cd python; PTOLEMY_PROFILE=... pytest`. `PTOLEMY_ENGINE` names another engine than the installed app's.
