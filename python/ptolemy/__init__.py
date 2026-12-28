# SPDX-License-Identifier: GPL-2.0-or-later
"""Macs in the Ptolemy emulator, for scripts and tests.

    import ptolemy
    with ptolemy.start(disk='base.img', ssh_config='ssh/config') as mac:   # on a copy that goes afterwards
        mac.wait_ssh()
        assert mac.run('nproc').stdout == '2\\n'
        mac.screen().save('desktop.png')
"""
from .host import Busy, Emulator, Error, Host, Usage, clone, look, new_disk
from .launch import Config, attach, host_mhz, installed, machines, percent_of, start
from .machine import Exited, Failed, Machine, Measured, Refused, Registers, Result, Screen, TimedOut
