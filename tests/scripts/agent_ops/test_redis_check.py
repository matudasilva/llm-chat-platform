import argparse
import json

import pytest

from app.core.settings import Settings
from scripts.agent_ops import redis_check


def arguments(path):
    return argparse.Namespace(host_ref=['123', 'host-secret', '4'],
                              password_ref=['123', 'password-secret', '5'],
                              port=6380, db=2, record=str(path))


@pytest.mark.parametrize('version', ['latest', '0', '-1', '1x'])
def test_refuses_unpinned_secret_versions(tmp_path, version):
    args = arguments(tmp_path / 'record')
    args.host_ref[2] = version
    with pytest.raises(ValueError):
        redis_check.binding(args)


def test_url_matches_application_escaping():
    password = 'a@b:/?#%'
    settings = Settings(_env_file=None, redis_host='localhost', redis_password=password,
                        redis_port=6380, redis_db=2, redis_ssl=True)
    assert redis_check.redis_url('localhost', password, 6380, 2) == settings.redis_url


async def test_check_writes_only_binding_and_prefix(monkeypatch, tmp_path, capsys):
    class FakeRedis:
        def __init__(self):
            self.values = {}
        async def ping(self): return True
        async def set(self, key, value, ex): self.values[key] = value
        async def get(self, key): return self.values.get(key)
        async def exists(self, key):
            self.values.pop(key, None)
            return 0
        async def ttl(self, key): return 120 if key in self.values else -2
        async def eval(self, script, n, counter, disabled, amount, flag, ttl):
            if script == redis_check.RESERVE_SCRIPT:
                if disabled in self.values or int(self.values.get(counter, 0)) + amount > flag: return 0
                self.values[counter] = int(self.values.get(counter, 0)) + amount
            else:
                self.values[counter] += amount
                if flag == '1': self.values[disabled] = '1'
            return 1
        async def delete(self, *keys):
            for key in keys: self.values.pop(key, None)
        async def aclose(self): pass
    fake = FakeRedis()
    async def resolve(ref): return 'sensitive-host' if ref['secret'] == 'host-secret' else 'sensitive-password'
    monkeypatch.setattr(redis_check, 'resolve', resolve)
    monkeypatch.setattr(redis_check, 'create_redis_client', lambda url, **kwargs: fake)
    record = tmp_path / 'record.json'
    assert await redis_check.run(arguments(record)) == 0
    data = json.loads(record.read_text())
    assert data['verdict'] == 'PASS'
    assert data['prefix'].startswith('orq47:check:')
    assert fake.values == {}
    output = record.read_text() + capsys.readouterr().err
    assert 'sensitive-host' not in output and 'sensitive-password' not in output


async def test_partial_script_failure_reports_unexpired_key_when_cleanup_fails(monkeypatch, tmp_path, capsys):
    class FailingRedis:
        def __init__(self):
            self.counter = None
        async def ping(self): return True
        async def set(self, *args, **kwargs): pass
        async def get(self, key): return 'ok'
        async def exists(self, key): return 0
        async def eval(self, script, count, counter, disabled, *args):
            self.counter = counter
            raise PermissionError('secret exception text')
        async def ttl(self, key): return -1 if key == self.counter else -2
        async def delete(self, *keys): raise PermissionError('secret exception text')
        async def aclose(self): pass
    fake = FailingRedis()
    async def resolve(ref): return 'sensitive-value'
    monkeypatch.setattr(redis_check, 'resolve', resolve)
    monkeypatch.setattr(redis_check, 'create_redis_client', lambda url, **kwargs: fake)
    record = tmp_path / 'record.json'
    assert await redis_check.run(arguments(record)) == 1
    data = json.loads(record.read_text())
    assert data['failed_step'] == 'reservation'
    assert data['unexpired_keys'] == [data['prefix'] + 'counter']
    out = capsys.readouterr().err
    assert data['prefix'] in out and data['unexpired_keys'][0] in out
    assert 'sensitive-value' not in out and 'secret exception text' not in out


async def test_secret_resolution_uses_declared_reference_and_suppresses_stderr(monkeypatch):
    calls = []
    class Process:
        returncode = 0
        async def communicate(self): return b'example-value', b'secret-error'
    async def spawn(*args, **kwargs):
        calls.append((args, kwargs))
        return Process()
    monkeypatch.setattr(redis_check.asyncio, 'create_subprocess_exec', spawn)
    value = await redis_check.resolve({'project': '123', 'secret': 'example-secret', 'version': '4'})
    assert value == 'example-value'
    assert calls[0][0] == ('gcloud', 'secrets', 'versions', 'access', '4', '--secret=' + 'example-secret', '--project=123')
    assert calls[0][1]['stderr'] == redis_check.asyncio.subprocess.DEVNULL


@pytest.mark.parametrize('status,output', [(1, b'present'), (0, b'')])
async def test_secret_resolution_failure_blocks(monkeypatch, status, output):
    class Process:
        returncode = status
        async def communicate(self): return output, None
    async def spawn(*args, **kwargs): return Process()
    monkeypatch.setattr(redis_check.asyncio, 'create_subprocess_exec', spawn)
    with pytest.raises(RuntimeError):
        await redis_check.resolve({'project': '123', 'secret': 'example-secret', 'version': '4'})


@pytest.fixture(scope='module')
def tls_redis():
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory(prefix='orq47-redis-tls-') as temporary:
        yield from _serve_tls_redis(Path(temporary))


def _serve_tls_redis(folder):
    import subprocess
    import uuid

    folder.chmod(0o755)
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                    '-keyout', str(folder / 'key.pem'), '-out', str(folder / 'cert.pem'),
                    '-days', '1', '-subj', '/CN=localhost',
                    '-addext', 'subjectAltName=DNS:localhost'], check=True, capture_output=True)
    # The container user must read both files, whatever the caller's umask.
    for name in ('key.pem', 'cert.pem'):
        (folder / name).chmod(0o644)
    name = 'orq47-check-' + uuid.uuid4().hex
    password = uuid.uuid4().hex + ':@/?'
    subprocess.run(['docker', 'run', '--rm', '-d', '--name', name, '-p', '127.0.0.1::6379',
                    '-v', str(folder) + ':/tls:ro', 'redis:7', 'redis-server', '--port', '0',
                    '--tls-port', '6379', '--tls-cert-file', '/tls/cert.pem', '--tls-key-file',
                    '/tls/key.pem', '--tls-ca-cert-file', '/tls/cert.pem', '--tls-auth-clients',
                    'no', '--requirepass', password], check=True, capture_output=True)
    try:
        port = int(subprocess.run(['docker', 'port', name, '6379/tcp'], check=True,
                                  capture_output=True, text=True).stdout.strip().rsplit(':', 1)[1])
        yield port, password, str(folder / 'cert.pem')
    finally:
        subprocess.run(['docker', 'stop', name], check=True, capture_output=True)


async def test_check_against_local_tls_redis(monkeypatch, tmp_path, tls_redis, capsys):
    import redis.asyncio as redis_async
    port, auth, ca = tls_redis
    async def resolve(ref): return 'localhost' if ref['secret'] == 'host-secret' else auth
    real_create = redis_check.create_redis_client
    monkeypatch.setattr(redis_check, 'resolve', resolve)
    monkeypatch.setattr(redis_check, 'create_redis_client',
                        lambda url, **kwargs: real_create(url, ssl_ca_certs=ca, **kwargs))
    admin = redis_async.Redis(host='localhost', port=port, password=auth, ssl=True, db=2,
                              ssl_ca_certs=ca, decode_responses=True)
    for _ in range(50):
        try:
            await admin.ping()
            break
        except redis_check.redis.exceptions.ConnectionError:
            await redis_check.asyncio.sleep(.1)
    args = arguments(tmp_path / 'tls-record.json')
    args.port = port
    assert await redis_check.run(args) == 0
    record = json.loads((tmp_path / 'tls-record.json').read_text())
    assert record['verdict'] == 'PASS'
    assert await admin.keys(record['prefix'] + '*') == []
    assert auth not in (tmp_path / 'tls-record.json').read_text() + capsys.readouterr().err
    await admin.aclose()


@pytest.mark.parametrize('deny_delete', [False, True])
async def test_local_tls_acl_partial_write_cleanup(monkeypatch, tmp_path, tls_redis, deny_delete, capsys):
    import uuid
    import redis.asyncio as redis_async
    port, auth, ca = tls_redis
    admin = redis_async.Redis(host='localhost', port=port, password=auth, ssl=True, db=2,
                              ssl_ca_certs=ca, decode_responses=True)
    username = 'check-' + uuid.uuid4().hex
    user_password = uuid.uuid4().hex
    rules = ['on', '>' + user_password, '~*', '+@all', '-expire']
    if deny_delete:
        rules.append('-del')
    await admin.execute_command('ACL', 'SETUSER', username, *rules)
    async def resolve(ref): return 'localhost' if ref['secret'] == 'host-secret' else user_password
    real_create = redis_check.create_redis_client
    monkeypatch.setattr(redis_check, 'resolve', resolve)
    def create_with_user(url, **kwargs):
        client = real_create(url, ssl_ca_certs=ca, **kwargs)
        client.connection_pool.connection_kwargs['username'] = username
        return client
    monkeypatch.setattr(redis_check, 'create_redis_client', create_with_user)
    record = tmp_path / 'acl-record.json'
    args = arguments(record)
    args.port = port
    try:
        assert await redis_check.run(args) == 1
        data = json.loads(record.read_text())
        key = data['prefix'] + 'counter'
        assert data['failed_step'] == 'reservation'
        assert key in data['unexpired_keys']
        assert await admin.exists(key) == int(deny_delete)
        output = capsys.readouterr().err
        assert data['prefix'] in output and key in output
        assert user_password not in output and auth not in output
        if deny_delete:
            assert await admin.ttl(key) == -1
            await admin.delete(key)
    finally:
        await admin.execute_command('ACL', 'DELUSER', username)
        await admin.aclose()


@pytest.fixture
def tls_check(tls_redis, tmp_path, monkeypatch):
    import sys
    from pathlib import Path

    import redis

    port, auth, ca = tls_redis
    args = arguments(tmp_path / 'tls-record.json')
    args.port = port
    fake_gcloud = tmp_path / 'gcloud'
    fake_gcloud.write_text(
        f'#!{sys.executable}\n'
        "import os, sys, time\n"
        "ref = tuple(sys.argv[1:])\n"
        "host = ('secrets', 'versions', 'access', '4', '--secret=' + 'host-secret', '--project=123')\n"
        "password = ('secrets', 'versions', 'access', '5', '--secret=' + 'password-secret', '--project=123')\n"
        "assert ref in (host, password)\n"
        "if os.environ.get('AC13_STALL_RESOLVE'):\n"
        "    with open(os.environ['AC13_READY'], 'w') as out:\n"
        "        out.write(str(os.getpid()))\n"
        "    time.sleep(120)\n"
        "if os.environ.get('AC13_EMPTY_SECRET') and ref == password:\n"
        "    sys.exit(0)\n"
        "sys.stderr.write(os.environ['AC13_TEST_PASSWORD'])\n"
        "sys.stdout.write('localhost' if ref == host else os.environ['AC13_TEST_PASSWORD'])\n",
        encoding='utf-8',
    )
    fake_gcloud.chmod(0o700)
    monkeypatch.setenv('PATH', f'{tmp_path}:/usr/bin:/bin')
    monkeypatch.setenv('SSL_CERT_FILE', ca)
    monkeypatch.setenv('AC13_TEST_PASSWORD', auth)
    monkeypatch.setenv('AC13_READY', str(tmp_path / 'ready'))
    monkeypatch.setenv('APP_SETTINGS_ENV_FILE', '')
    cli = ['--host-ref', *args.host_ref, '--password-ref', *args.password_ref,
           '--port', str(port), '--db', str(args.db), '--record', args.record]
    with redis.Redis(host='localhost', port=port, password=auth, db=args.db,
                     ssl=True, ssl_ca_certs=ca, decode_responses=True) as admin:
        yield args, cli, admin, Path(args.record)


def _instrumented_worker(mode, username=None):
    """Use real TLS Redis and stop at actual I/O boundaries inside the worker."""
    import asyncio
    import os
    import sys
    import time
    from pathlib import Path

    args = redis_check.parser().parse_args()
    create = redis_check.create_redis_client
    resolve = redis_check.resolve
    state = {'evals': 0}

    def pause(label):
        if mode == label:
            Path(os.environ['AC13_READY']).write_text(str(os.getpid()), encoding='utf-8')
            time.sleep(120)

    async def hooked_resolve(ref):
        value = await resolve(ref)
        pause('resolve')
        return value

    def hooked_create(url, **kwargs):
        client = create(url, **kwargs)
        if username:
            client.connection_pool.connection_kwargs['username'] = username
        ping, set_value, evaluate, ttl, delete = (
            client.ping, client.set, client.eval, client.ttl, client.delete
        )

        if mode == 'expiry_timeout':
            async def exists_stalls(*keys):
                await asyncio.sleep(120)
            client.exists = exists_stalls

        async def hooked_ping():
            result = await ping()
            pause('ping')
            return result

        async def hooked_set(*args, **kwargs):
            result = await set_value(*args, **kwargs)
            pause('expiry')
            return result

        async def hooked_eval(source, count, counter, disabled, *values):
            state['evals'] += 1
            if mode == 'steps_and_cleanup_timeout':
                await asyncio.sleep(120)
            if mode == 'evicted_counter' and source == redis_check.SETTLE_SCRIPT:
                await delete(counter)
            elif mode == 'noninteger_counter' and state['evals'] == 1:
                await set_value(counter, 'not-an-integer', ex=redis_check.TTL)
            elif mode == 'settlement_denied' and source == redis_check.SETTLE_SCRIPT:
                await client.execute_command('ACL', 'SETUSER', username, '-set')
            elif mode == 'missing_ttl' and state['evals'] == 1:
                await set_value(counter, '5')
                return 1
            try:
                result = await evaluate(source, count, counter, disabled, *values)
            except Exception:
                pause('acl_after_eval')
                raise
            pause('settlement' if source == redis_check.SETTLE_SCRIPT else 'reservation')
            return result

        async def hooked_ttl(key):
            remaining = await ttl(key)
            print(f'ttl {state["evals"]} {key} {remaining}', flush=True)
            return remaining

        async def hooked_delete(*keys):
            pause('cleanup')
            if mode in ('cleanup_timeout', 'steps_and_cleanup_timeout'):
                await asyncio.sleep(120)
            return await delete(*keys)

        client.ping, client.set, client.eval = hooked_ping, hooked_set, hooked_eval
        client.ttl, client.delete = hooked_ttl, hooked_delete
        execute, seen = client.execute_command, {}

        async def boundary_execute(*command, **options):
            name = command[0].lower()
            seen[name] = occurrence = seen.get(name, 0) + 1  # captured: the TTL reads run concurrently
            if mode == 'trace':
                print('command ' + name, flush=True)
            pause(f'before:{name}:{occurrence}')
            result = await execute(*command, **options)
            pause(f'after:{name}:{occurrence}')
            return result

        client.execute_command = boundary_execute
        return client

    redis_check.resolve = hooked_resolve
    redis_check.create_redis_client = hooked_create
    phase_fd = os.environ.get(redis_check.PHASE_FD_ENV)
    sys.exit(asyncio.run(redis_check.run(
        args, prefix=os.environ.get('AC13_SUPERVISOR_PREFIX'), phase_fd=int(phase_fd) if phase_fd else None,
    )))


def _instrumented_command(mode, cli, username=None):
    import sys
    from pathlib import Path

    bootstrap = (
        'import runpy, sys; '
        'path, mode, user = sys.argv[1:4]; del sys.argv[1:4]; '
        'runpy.run_path(path)["_instrumented_worker"](mode, user or None)'
    )
    return [sys.executable, '-c', bootstrap, str(Path(__file__).resolve()), mode, username or '', *cli]


def _await_pid(path, process):
    import time

    deadline = time.monotonic() + 12
    while not path.exists() and process.poll() is None and time.monotonic() < deadline:
        time.sleep(.02)
    return int(path.read_text(encoding='utf-8'))


# Redis state changes only through commands, so a kill at any instant leaves the state of one of these
# boundaries. The expiry wait polls EXISTS a variable number of times; the polls are read-only.
SCRIPT_CALL = ['eval', 'ttl', 'ttl']
COMMANDS = ['ping', 'set', 'get', 'exists', *SCRIPT_CALL * 4, 'del']


def _boundaries():
    seen = {}
    points = ['before:ping:1']
    for name in COMMANDS:
        seen[name] = seen.get(name, 0) + 1
        points.append(f'after:{name}:{seen[name]}')
    return points


def test_kill_boundaries_cover_every_command_the_check_sends(tls_check):
    import itertools
    import subprocess

    _, cli, _, _ = tls_check
    result = subprocess.run(_instrumented_command('trace', cli), capture_output=True, text=True, timeout=40)

    assert result.returncode == 0, result.stderr
    sent = [line.split()[1] for line in result.stdout.splitlines() if line.startswith('command ')]
    collapsed = []
    for name, group in itertools.groupby(sent):
        collapsed += [name] if name == 'exists' else list(group)
    assert collapsed == COMMANDS


@pytest.mark.parametrize('point', _boundaries())
def test_killed_at_a_command_boundary_leaves_only_scoped_expiring_keys(tls_check, tmp_path, point):
    import subprocess

    _, cli, admin, record = tls_check
    baseline = set(admin.scan_iter())
    with subprocess.Popen(_instrumented_command(point, cli),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        try:
            assert _await_pid(tmp_path / 'ready', proc) == proc.pid
            data = json.loads(record.read_text(encoding='utf-8'))
            assert data['verdict'] == 'BLOCK'
            proc.kill()
            _, stderr = proc.communicate(timeout=3)
            assert proc.returncode < 0
            assert f"prefix={data['prefix']} record={record}" in stderr
            left = set(admin.scan_iter()) - baseline
            assert all(key.startswith(data['prefix']) for key in left)
            # -2: the short-lived key expired between the scan and this read.
            assert all(ttl == -2 or 0 <= ttl <= redis_check.TTL for ttl in map(admin.ttl, left))
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=3)
            if record.exists():
                for key in admin.scan_iter(match=json.loads(record.read_text(encoding='utf-8'))['prefix'] + '*'):
                    admin.delete(key)


@pytest.mark.parametrize('case', ['resolve', 'ping', 'expiry', 'reservation', 'settlement', 'cleanup',
                                  'acl_after_eval'])
def test_killed_at_step_leaves_only_scoped_keys(tls_check, tmp_path, monkeypatch, case):
    import subprocess
    import uuid

    _, cli, admin, record = tls_check
    baseline = set(admin.scan_iter())
    username = None
    if case == 'acl_after_eval':
        username = 'interrupted-check'
        password = uuid.uuid4().hex
        admin.execute_command('ACL', 'SETUSER', username, 'on', '>' + password, '~*', '+@all', '-expire')
        monkeypatch.setenv('AC13_TEST_PASSWORD', password)
    mode = case
    with subprocess.Popen(_instrumented_command(mode, cli, username),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        try:
            assert _await_pid(tmp_path / 'ready', proc) == proc.pid
            data = json.loads(record.read_text(encoding='utf-8'))
            assert data['verdict'] == 'BLOCK'
            proc.kill()
            stdout, stderr = proc.communicate(timeout=3)
            assert proc.returncode < 0
            assert f"prefix={data['prefix']} record={record}" in stderr
            scoped = set(admin.scan_iter()) - baseline
            assert all(key.startswith(data['prefix']) for key in scoped), stdout
            if mode in ('expiry', 'reservation', 'settlement', 'cleanup', 'acl_after_eval'):
                assert scoped
            if mode == 'acl_after_eval':
                assert {key for key in scoped if admin.ttl(key) == -1} == {data['prefix'] + 'counter'}
            else:
                assert all(0 <= admin.ttl(key) <= redis_check.TTL for key in scoped)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=3)
            if record.exists():
                prefix = json.loads(record.read_text(encoding='utf-8'))['prefix']
                for key in admin.scan_iter(match=prefix + '*'):
                    admin.delete(key)
            if username:
                admin.execute_command('ACL', 'DELUSER', username)


@pytest.mark.parametrize(('mode', 'verdict', 'eval_count'), [
    ('evicted_counter', 'PASS', 4),
    ('noninteger_counter', 'BLOCK', 1),
    ('missing_ttl', 'BLOCK', 1),
])
def test_script_ttl_reads_include_failed_and_recreated_counters(tls_check, mode, verdict, eval_count):
    import subprocess

    _, cli, admin, record = tls_check
    result = subprocess.run(_instrumented_command(mode, cli), capture_output=True, text=True, timeout=15)
    data = json.loads(record.read_text(encoding='utf-8'))
    assert result.returncode == (0 if verdict == 'PASS' else 1), result.stderr
    assert data['verdict'] == verdict
    observations = {}
    for line in result.stdout.splitlines():
        _, index, key, ttl = line.split()
        observations.setdefault(int(index), {})[key] = int(ttl)
    assert sorted(observations) == list(range(1, eval_count + 1))
    assert all(set(keys) == {data['prefix'] + 'counter', data['prefix'] + 'disabled'}
               for keys in observations.values())
    counter = data['prefix'] + 'counter'
    if mode == 'missing_ttl':
        assert observations[1][counter] == -1
    else:
        assert all(0 <= keys[counter] <= redis_check.TTL for keys in observations.values())
    if mode == 'evicted_counter':
        assert observations[3][data['prefix'] + 'disabled'] > 0
    assert list(admin.scan_iter(match=data['prefix'] + '*')) == []


def _cli_command(cli):
    import sys

    return [sys.executable, '-m', 'scripts.agent_ops.redis_check', *cli]


def _supervised_command(worker):
    import sys

    return [sys.executable, '-c',
            'import os, sys, time, uuid; from scripts.agent_ops.redis_check import supervise; '
            'prefix = "orq47:check:" + str(uuid.uuid4()) + ":"; '
            'os.environ["AC13_SUPERVISOR_PREFIX"] = prefix; '
            'raise SystemExit(supervise(sys.argv[1:], prefix, time.monotonic()))',
            *worker]


@pytest.mark.timeout(70)
def test_resolution_uses_full_steps_deadline_and_reaps_gcloud(tls_check, tmp_path, monkeypatch):
    import os
    import subprocess
    import time

    _, cli, _, record = tls_check
    monkeypatch.setenv('AC13_STALL_RESOLVE', '1')
    start = time.monotonic()
    with subprocess.Popen(_cli_command(cli), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        pid = _await_pid(tmp_path / 'ready', proc)
        _, stderr = proc.communicate(timeout=58)
    elapsed = time.monotonic() - start
    assert redis_check.STEPS_S - .5 <= elapsed < redis_check.STEPS_S + 2, elapsed
    assert proc.returncode == 1, stderr
    assert not os.path.exists(f'/proc/{pid}')
    data = json.loads(record.read_text(encoding='utf-8'))
    assert data['failed_step'] == 'resolve'
    assert data['steps']['resolve']['result'] == 'BLOCK'
    assert data['prefix'] in stderr


@pytest.mark.timeout(75)
def test_hard_deadline_kills_an_unresponsive_worker(tls_check, tmp_path):
    import os
    import subprocess
    import time

    _, cli, admin, record = tls_check
    start = time.monotonic()
    with subprocess.Popen(_supervised_command(_instrumented_command('cleanup', cli)),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        pid = _await_pid(tmp_path / 'ready', proc)
        _, stderr = proc.communicate(timeout=62)
    elapsed = time.monotonic() - start
    assert redis_check.HARD_STOP_S - .2 <= elapsed < 60, elapsed
    assert proc.returncode == 1 and 'step=cleanup reason=timeout' in stderr
    assert not os.path.exists(f'/proc/{pid}')
    data = json.loads(record.read_text(encoding='utf-8'))
    assert data['verdict'] == 'BLOCK' and data['prefix'] in stderr
    for key in admin.scan_iter(match=data['prefix'] + '*'):
        assert 0 <= admin.ttl(key) <= redis_check.TTL
        admin.delete(key)


def test_cleanup_has_its_own_ten_second_deadline(tls_check):
    import subprocess

    _, cli, admin, record = tls_check
    result = subprocess.run(_instrumented_command('cleanup_timeout', cli), capture_output=True,
                            text=True, timeout=18)
    data = json.loads(record.read_text(encoding='utf-8'))
    assert result.returncode == 1 and data['failed_step'] == 'cleanup', result.stderr
    elapsed = data['steps']['cleanup']['elapsed_s']
    assert 9.9 <= elapsed < 11, elapsed
    for key in admin.scan_iter(match=data['prefix'] + '*'):
        assert 0 <= admin.ttl(key) <= redis_check.TTL
        admin.delete(key)


@pytest.mark.parametrize(('step', 'denied_command', 'mode'), [
    ('ping', '-ping', 'regular'),
    ('expiry', '-set', 'regular'),
    ('settlement', None, 'settlement_denied'),
])
def test_local_tls_step_failures(tls_check, monkeypatch, step, denied_command, mode):
    import subprocess
    import uuid

    _, cli, admin, record = tls_check
    username = 'step-check'
    password = uuid.uuid4().hex
    rules = ['on', '>' + password, '~*', '+@all']
    if denied_command:
        rules.append(denied_command)
    admin.execute_command('ACL', 'SETUSER', username, *rules)
    monkeypatch.setenv('AC13_TEST_PASSWORD', password)
    try:
        result = subprocess.run(_instrumented_command(mode, cli, username), capture_output=True,
                                text=True, timeout=15)
        data = json.loads(record.read_text(encoding='utf-8'))
        assert result.returncode == 1 and data['failed_step'] == step, result.stderr
        assert data['steps'][step]['result'] == 'BLOCK'
        assert data['unexpired_keys'] == []
        assert list(admin.scan_iter(match=data['prefix'] + '*')) == []
        assert password not in result.stdout + result.stderr + record.read_text(encoding='utf-8')
    finally:
        admin.execute_command('ACL', 'DELUSER', username)


@pytest.mark.parametrize('secret_state', ['valid', 'empty', 'latest'])
def test_cli_enforces_binding_and_redacts_values(tls_check, monkeypatch, secret_state):
    import subprocess

    args, cli, admin, record = tls_check
    baseline = set(admin.scan_iter())
    if secret_state == 'empty':
        monkeypatch.setenv('AC13_EMPTY_SECRET', '1')
    if secret_state == 'latest':
        cli[cli.index('4')] = 'latest'
    result = subprocess.run(_cli_command(cli), capture_output=True, text=True, timeout=12)
    assert result.returncode == (0 if secret_state == 'valid' else 1), result.stderr
    assert set(admin.scan_iter()) == baseline
    if secret_state == 'latest':
        assert not record.exists()
        return
    payload = record.read_text(encoding='utf-8')
    data = json.loads(payload)
    assert data['binding'] == redis_check.binding(args)
    assert redis_check.os.environ['AC13_TEST_PASSWORD'] not in result.stdout + result.stderr + payload
    assert 'localhost' not in result.stdout + result.stderr + payload
    assert data['prefix'] in result.stderr
    if secret_state == 'empty':
        assert data['failed_step'] == 'resolve'
        assert set(data['steps']) == {'resolve'}
    else:
        assert data['verdict'] == 'PASS'
        assert all(item['result'] == 'PASS' for item in data['steps'].values())


@pytest.mark.parametrize('signal_name', ['SIGINT', 'SIGTERM'])
def test_supervisor_interrupt_terminates_worker(tls_check, tmp_path, signal_name):
    import os
    import signal
    import subprocess

    _, cli, admin, record = tls_check
    with subprocess.Popen(_supervised_command(_instrumented_command('settlement', cli)),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        pid = _await_pid(tmp_path / 'ready', proc)
        proc.send_signal(getattr(signal, signal_name))
        _, stderr = proc.communicate(timeout=3)
    data = json.loads(record.read_text(encoding='utf-8'))
    assert proc.returncode == 1 and 'step=settlement reason=interrupted' in stderr and data['prefix'] in stderr
    assert not os.path.exists(f'/proc/{pid}')
    keys = list(admin.scan_iter(match=data['prefix'] + '*'))
    assert len(keys) == 2 and all(0 <= admin.ttl(key) <= redis_check.TTL for key in keys)
    admin.delete(*keys)


def test_probe_expiry_fails_if_disappearance_is_not_observed_within_five_seconds(tls_check):
    import subprocess

    _, cli, admin, record = tls_check
    result = subprocess.run(_instrumented_command('expiry_timeout', cli), capture_output=True,
                            text=True, timeout=12)
    data = json.loads(record.read_text(encoding='utf-8'))
    assert result.returncode == 1 and data['failed_step'] == 'expiry', result.stderr
    assert 4.9 <= data['steps']['expiry']['elapsed_s'] < 6
    assert data['steps']['cleanup']['result'] == 'PASS'
    assert list(admin.scan_iter(match=data['prefix'] + '*')) == []


@pytest.mark.timeout(70)
def test_steps_and_cleanup_share_fifty_five_second_budget(tls_check):
    import subprocess
    import time

    _, cli, admin, record = tls_check
    start = time.monotonic()
    result = subprocess.run(_supervised_command(_instrumented_command('steps_and_cleanup_timeout', cli)),
                            capture_output=True, text=True, timeout=59)
    elapsed = time.monotonic() - start
    data = json.loads(record.read_text(encoding='utf-8'))
    assert result.returncode == 1 and data['failed_step'] == 'reservation', result.stderr
    assert data['steps']['reservation']['result'] == 'BLOCK'
    assert data['steps']['cleanup']['result'] == 'BLOCK'
    assert 54.8 <= elapsed < 57, elapsed
    assert list(admin.scan_iter(match=data['prefix'] + '*')) == []


def test_cli_rejects_untrusted_tls_certificate(tls_check, tmp_path, monkeypatch):
    import subprocess

    _, cli, admin, record = tls_check
    monkeypatch.setenv('SSL_CERT_FILE', str(tmp_path / 'untrusted.pem'))
    baseline = set(admin.scan_iter())
    result = subprocess.run(_cli_command(cli), capture_output=True, text=True, timeout=12)
    data = json.loads(record.read_text(encoding='utf-8'))
    assert result.returncode == 1 and data['failed_step'] == 'ping', result.stderr
    assert data['prefix'] in result.stderr and 'localhost' not in result.stderr
    assert set(admin.scan_iter()) == baseline
