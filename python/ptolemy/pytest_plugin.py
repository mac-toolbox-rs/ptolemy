# SPDX-License-Identifier: GPL-2.0-or-later
"""Fixtures for tests in a Mac:

    def test_two_cpus(mac):                 # a machine of its own, on fresh copies of the disks
        assert mac.run('nproc').stdout == '2\\n'

    @pytest.mark.mac(cpus=1, ram=512)       # another configuration
    def test_small(mac): ...

mac: a new machine for the test, its SSH server ready. shared_mac: one for all tests that take it. start_mac: a function that
starts more. The machine is described by a TOML file (ptolemy.Config): --mac-profile, or PTOLEMY_PROFILE; without one these
tests are skipped. A failed test's screen, registers and log go to --mac-artifacts.
"""
import os, pathlib, re
import pytest
from . import Config, Error, start

_live = pytest.StashKey[list]()


def pytest_addoption(parser):
    g = parser.getgroup('ptolemy')
    g.addoption('--mac-profile', default=os.environ.get('PTOLEMY_PROFILE'), help='TOML file of the machine (PTOLEMY_PROFILE)')
    g.addoption('--mac-wait', type=float, default=600, help='seconds to wait for room beside other emulators (600)')
    g.addoption('--mac-artifacts', default='mac-artifacts', help='folder for what failed tests leave')


def pytest_configure(config):
    config.addinivalue_line('markers', 'mac(**settings): settings of ptolemy.Config for the machine of this test')
    config.stash[_live] = []


def _start(request, boot=True, name=None, **changes):
    profile = request.config.getoption('--mac-profile')
    if not profile: pytest.skip('no machine is described: --mac-profile or PTOLEMY_PROFILE')
    m = start(Config.load(profile, **changes), name or request.node.name or 'shared', request.config.getoption('--mac-wait'))
    request.config.stash[_live].append(m)
    def end(): request.config.stash[_live].remove(m); m.stop()
    request.addfinalizer(end)
    if boot and m.ssh_port and m.ssh_config: m.wait_ssh()
    return m


def _settings(request): return {k: v for mark in reversed(list(request.node.iter_markers('mac'))) for k, v in mark.kwargs.items()}


@pytest.fixture
def mac(request): return _start(request, **_settings(request))


@pytest.fixture
def start_mac(request):
    """start_mac(cpus=1): a machine, as many times as the test wants. boot=False: do not wait for its SSH server."""
    return lambda **changes: _start(request, **_settings(request) | changes)


@pytest.fixture(scope='session')
def shared_mac(request): return _start(request, name='shared')


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if report.failed:
        for m in item.config.stash[_live]:
            at = pathlib.Path(item.config.getoption('--mac-artifacts')) / (re.sub(r'[^A-Za-z0-9._-]+', '-', item.nodeid)[-80:] + f'-{call.when}-{m.name}')
            said = []
            for name, get in (('log.txt', lambda: m.log().encode()), ('registers.txt', lambda: repr(m.registers()).encode()), ('screen.png', lambda: m.screen().png())):
                try: b = get()
                except (Error, OSError) as e: said.append(f'{name}: {e}'); continue
                at.mkdir(parents=True, exist_ok=True); (at / name).write_bytes(b); said.append(str(at / name))
            report.sections.append((f'Mac {m.name}', '\n'.join(said)))
    return report
