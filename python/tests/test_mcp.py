"""tools/mcp.py as a client sees it."""
import base64, json, os, pathlib, subprocess, sys
import pytest

SERVER = pathlib.Path(__file__).resolve().parents[2] / 'tools' / 'mcp.py'


class Client:
    def __init__(self, *options, **env):
        self.p = subprocess.Popen([sys.executable, SERVER, *options], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=dict(os.environ, **env))
        self.n = 0

    def ask(self, method, **params):
        self.n += 1
        self.p.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': self.n, 'method': method, 'params': params}) + '\n'); self.p.stdin.flush()
        r = json.loads(self.p.stdout.readline()); assert r['id'] == self.n
        return r

    def call(self, tool, /, error=False, **arguments):
        r = self.ask('tools/call', name=tool, arguments=arguments)['result']
        assert bool(r.get('isError')) == error, r
        return r['content'][0]['text'] if len(r['content']) == 1 else r['content']

    def close(self): self.p.stdin.close(); assert self.p.wait(20) == 0


@pytest.fixture
def client(tmp_path):
    c = Client(PTOLEMY_STATE=str(tmp_path), HOME=str(tmp_path)); yield c
    c.close()


def test_protocol(client):
    assert client.ask('initialize', protocolVersion='2025-06-18')['result']['serverInfo']['name'] == 'ptolemy'
    tools = {t['name']: t for t in client.ask('tools/list')['result']['tools']}
    assert {'machines', 'host', 'start', 'stop', 'screenshot', 'click', 'type', 'run', 'memory', 'registers'} <= set(tools)
    assert 'machine' in tools['click']['inputSchema']['properties'] and 'machine' not in tools['start']['inputSchema']['properties']
    assert client.ask('nonsense')['error']['code'] == -32601
    client.p.stdin.write('junk\n'); client.p.stdin.flush(); assert json.loads(client.p.stdout.readline())['error']['code'] == -32700


def test_refusals(client):
    assert 'There are no machines' in client.call('machines') and 'free for a machine' in client.call('host')
    for name, a, says in (('screenshot', {}, 'No machine'), ('start', {}, 'without --profile'), ('stop', {'name': 'x'}, 'Only machines'),
                          ('click', {'x': 1}, 'y is missing'), ('click', {'x': -1, 'y': 1}, 'out of range'), ('click', {'x': True, 'y': 1}, 'type integer'),
                          ('type', {'text': 'a', 'speed': 1}, 'takes no speed'), ('format', {}, 'No tool')):
        assert says in client.call(name, error=True, **a)


def test_a_machine(request):
    profile = request.config.getoption('--mac-profile')
    if not profile: pytest.skip('no machine is described')
    c = Client('--profile', profile)
    try:
        assert 'runs' in c.call('start', name='by mcp', cpus=1, ram=512)
        assert '1 CPUs' in c.call('machines') and 'by mcp' in c.call('host')
        assert c.call('run', machine='by mcp', command='nproc; exit 4') == '1\n\n[exit 4]'
        size, picture = c.call('screenshot', machine='by mcp')
        assert size['text'] == '1024 x 768' and base64.b64decode(picture['data'])[:4] == b'\x89PNG'
        c.call('pause', machine='by mcp'); r = c.call('registers', machine='by mcp'); assert 'pc=' in r and r == c.call('registers', machine='by mcp')
        a = c.call('memory', machine='by mcp', address='910', size=32); assert a.startswith('00000910  '); c.call('resume', machine='by mcp')
        if 'Terminal' in a:  # the front program's name; elsewhere there is no window to type into
            c.call('click', machine='by mcp', x=450, y=330); c.call('type', machine='by mcp', text='echo Typed > /tmp/t\n')
            assert c.call('run', machine='by mcp', command='sleep 1; cat /tmp/t').startswith('Typed')
        assert 'There is a machine named' in c.call('start', error=True, name='by mcp')
        c.call('stop', name='by mcp'); assert 'by mcp' not in c.call('machines')
    finally: c.close()
