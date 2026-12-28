# SPDX-License-Identifier: GPL-2.0-or-later
"""python3 -m ptolemy: which emulators run on this computer, and simple things to do with them."""
import argparse, sys
from . import Config, Error, attach, clone, look, new_disk, start


p = argparse.ArgumentParser(prog='ptolemy', description=__doc__)
s = p.add_subparsers(dest='do', required=True)
s.add_parser('ps', help='what runs and what is free'); s.add_parser('top', help='the same, again and again')
q = s.add_parser('start', help='start a machine of a TOML file on copies of its disks; Ctrl-C throws it away'); q.add_argument('profile')
q.add_argument('--cpus', type=int); q.add_argument('--mhz', type=int, help='0: full speed'); q.add_argument('--ram', type=int, help='MB')
q.add_argument('--name', default='test'); q.add_argument('--wait', type=float, default=600); q.add_argument('--window', action='store_true')
q.add_argument('--keep', action='store_true', help='it runs on, and its disks stay')
q = s.add_parser('stop', help='end a machine of this library at once'); q.add_argument('name')
q = s.add_parser('shot', help='its screen as a PNG file'); q.add_argument('file'); q.add_argument('name', nargs='?')
q = s.add_parser('run', help='a command in its shell'); q.add_argument('name'); q.add_argument('command')
q = s.add_parser('click', help='take control of a running machine: a click'); q.add_argument('name'); q.add_argument('x', type=int); q.add_argument('y', type=int); q.add_argument('--count', type=int, default=1)
q = s.add_parser('type', help='text'); q.add_argument('name'); q.add_argument('text')
q = s.add_parser('key', help='keys together, such as command+q'); q.add_argument('name'); q.add_argument('keys')
q = s.add_parser('clone', help='a copy of a disk that shares its blocks'); q.add_argument('source'); q.add_argument('target')
q = s.add_parser('disk', help='a new disk image'); q.add_argument('file'); q.add_argument('megabytes', type=int); q.add_argument('--folder'); q.add_argument('--volume', default='Test')
a = p.parse_args()
try:
    if a.do == 'ps': print(look())
    elif a.do == 'top':
        while True: h = look(2.); print('\033[H\033[J', end=''); print(h)
    elif a.do == 'start':
        c = {k: v for k in ('cpus', 'ram') if (v := getattr(a, k)) is not None}
        if a.mhz is not None: c['mhz'] = a.mhz or None
        if a.window: c['window'] = True
        m = start(Config.load(a.profile, **c), a.name, a.wait, a.keep)
        print(f'{m.name}: process {m.process.pid}, SSH on 127.0.0.1:{m.ssh_port}, {m.folder}', flush=True)
        if a.keep: m.close()
        else: m.process.wait()
    elif a.do == 'stop':
        m = attach(a.name)
        if not m.folder: raise Error(f'{a.name} was not started by this library: shut it down yourself')
        m.ask('quit')
    elif a.do == 'shot': attach(a.name).screen().save(a.file)
    elif a.do == 'run':
        r = attach(a.name).run(a.command, 3600, check=False); print(r.stdout, end=''); print(r.stderr, end='', file=sys.stderr); sys.exit(r.status)
    elif a.do == 'click': attach(a.name).click(a.x, a.y, a.count)
    elif a.do == 'type': attach(a.name).type(a.text)
    elif a.do == 'key': attach(a.name).key(a.keys)
    elif a.do == 'clone': clone(a.source, a.target)
    elif a.do == 'disk': new_disk(a.file, a.megabytes, a.volume, a.folder)
except (Error, OSError, ValueError) as e: sys.exit(f'ptolemy: {e}')
except KeyboardInterrupt: sys.exit(130)
